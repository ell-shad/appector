import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

from appector.updater import (
    VERIFY_FAILED,
    VERIFY_OK,
    VERIFY_UNAVAILABLE,
    _is_newer,
    check_for_update,
    verify_checksum_signature,
)


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class DebianVersionTests(unittest.TestCase):
    def test_debian_version_ordering(self):
        self.assertTrue(_is_newer("v1:1.0", "2.0"))
        self.assertTrue(_is_newer("1.0+git1", "1.0"))
        self.assertFalse(_is_newer("1.0~beta1", "1.0"))
        self.assertFalse(_is_newer("1.0-1", "1.0-2"))
        self.assertFalse(_is_newer("v0.1.0", "0.1.0"))

    def test_rejects_invalid_versions(self):
        with self.assertRaises(ValueError):
            _is_newer("1.0; touch /tmp/not-run", "0.9")


class DpkgFallbackTests(unittest.TestCase):
    """A-06: update checks work without dpkg, and say so at WARNING."""

    def test_missing_dpkg_falls_back_to_the_in_process_comparator(self):
        with patch("appector.updater.subprocess.run", side_effect=FileNotFoundError):
            with self.assertLogs("appector.updater", level="WARNING") as logs:
                self.assertTrue(_is_newer("1:1.0", "2.0"))
                self.assertTrue(_is_newer("1.0+git1", "1.0"))
                self.assertFalse(_is_newer("1.0~beta1", "1.0"))
                self.assertFalse(_is_newer("1.0-1", "1.0-2"))
        self.assertTrue(
            any("dpkg is not available" in line for line in logs.output)
        )

    def test_other_dpkg_failures_still_fail_loudly(self):
        failure = subprocess.TimeoutExpired(["dpkg"], 5)
        with patch("appector.updater.subprocess.run", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "Could not validate"):
                _is_newer("1.0", "0.9")


class ReleaseCheckTests(unittest.TestCase):
    def _response(self, payload):
        return _Response(json.dumps(payload).encode("utf-8"))

    def test_newer_release_is_reported(self):
        payload = {
            "tag_name": "v0.2.0",
            "html_url": (
                "https://github.com/ell-shad/appector/"
                "releases/tag/v0.2.0"
            ),
        }
        with patch("appector.updater.urlopen", return_value=self._response(payload)):
            result = check_for_update("0.1.0")
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "0.2.0")

    def test_untrusted_release_url_is_rejected(self):
        payload = {
            "tag_name": "v0.2.0",
            "html_url": "file:///tmp/not-a-release",
        }
        with patch("appector.updater.urlopen", return_value=self._response(payload)):
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                check_for_update("0.1.0")

    def test_non_object_api_response_is_rejected(self):
        with patch("appector.updater.urlopen", return_value=self._response([])):
            with self.assertRaisesRegex(RuntimeError, "invalid release response"):
                check_for_update("0.1.0")

    def test_missing_stable_release_is_reported_without_crashing(self):
        error = HTTPError(
            "https://api.github.com/releases/latest",
            404,
            "Not Found",
            hdrs=None,
            fp=None,
        )
        with patch("appector.updater.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "no published stable release"):
                check_for_update("0.1.0")


class _HeaderResponse(_Response):
    """A fake response carrying HTTP headers, like urllib's does."""

    def __init__(self, payload, headers=None):
        super().__init__(payload)
        self.headers = headers or {}


class UpdateCheckHardeningTests(unittest.TestCase):
    """Roadmap 5.1b: bounded reads, conditional requests, strict assets."""

    def _payload(self, **overrides):
        payload = {
            "tag_name": "v0.5.0",
            "html_url": (
                "https://github.com/ell-shad/appector/releases/tag/v0.5.0"
            ),
            "assets": [],
        }
        payload.update(overrides)
        return payload

    def _check(self, payload, etag=None, headers=None):
        with patch("appector.updater.urlopen") as urlopen:
            urlopen.return_value = _HeaderResponse(
                json.dumps(payload).encode("utf-8"), headers
            )
            result = check_for_update("0.1.0", etag=etag)
        return result, urlopen

    def test_an_oversized_content_length_is_refused_before_reading(self):
        with patch("appector.updater.urlopen") as urlopen:
            urlopen.return_value = _HeaderResponse(
                b"{}",
                {"Content-Length": str(2 * 1024 * 1024)},
            )
            with self.assertRaisesRegex(RuntimeError, "oversized"):
                check_for_update("0.1.0")

    def test_a_body_larger_than_the_bound_is_refused(self):
        # No (or lying) Content-Length: the bounded read is the authority.
        with patch("appector.updater.urlopen") as urlopen:
            urlopen.return_value = _HeaderResponse(
                b'{"tag_name": "' + b"x" * (1024 * 1024 + 64) + b'"}',
                {},
            )
            with self.assertRaisesRegex(RuntimeError, "oversized"):
                check_for_update("0.1.0")

    def test_a_conditional_request_sends_the_etag(self):
        _result, urlopen = self._check(
            self._payload(), etag='"abc123"'
        )
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("If-none-match"), '"abc123"')

    def test_a_304_answer_keeps_the_cached_metadata(self):
        error = HTTPError(
            "https://api.github.com/releases/latest",
            304,
            "Not Modified",
            {},
            None,
        )
        with patch("appector.updater.urlopen", side_effect=error):
            result = check_for_update("0.1.0", etag='"abc123"')

        self.assertTrue(result["not_modified"])
        self.assertEqual(result["etag"], '"abc123"')

    def test_the_response_etag_is_returned_for_the_next_check(self):
        result, _urlopen = self._check(
            self._payload(), headers={"ETag": '"xyz789"'}
        )
        self.assertEqual(result["etag"], '"xyz789"')
        self.assertFalse(result["not_modified"])

    def test_an_untagged_response_returns_a_null_etag(self):
        result, _urlopen = self._check(self._payload())
        self.assertIsNone(result["etag"])

    def test_a_pre_release_from_the_stable_endpoint_is_refused(self):
        for flag in ("prerelease", "draft"):
            with self.subTest(flag=flag):
                with patch("appector.updater.urlopen") as urlopen:
                    urlopen.return_value = _HeaderResponse(
                        json.dumps(self._payload(**{flag: True})).encode(),
                        {},
                    )
                    with self.assertRaisesRegex(RuntimeError, "pre-release"):
                        check_for_update("0.1.0")

    def test_assets_are_validated_against_the_exact_download_path(self):
        good = {
            "name": "appector_0.5.0_all.deb",
            "browser_download_url": (
                "https://github.com/ell-shad/appector/releases/download/"
                "v0.5.0/appector_0.5.0_all.deb"
            ),
            "size": 123,
            "digest": "sha256-deadbeef",
        }
        attacks = [
            # http, off-host, credentials, query, fragment
            dict(good, browser_download_url=good["browser_download_url"].replace("https://", "http://")),
            dict(good, browser_download_url="https://evil.example/" + good["browser_download_url"].rsplit("/", 1)[-1]),
            dict(good, browser_download_url="https://user:pass@github.com/ell-shad/appector/releases/download/v0.5.0/appector_0.5.0_all.deb"),
            dict(good, browser_download_url=good["browser_download_url"] + "?x=1"),
            dict(good, browser_download_url=good["browser_download_url"] + "#x"),
            # wrong repo, wrong tag, traversal, renamed asset
            dict(good, browser_download_url="https://github.com/other/repo/releases/download/v0.5.0/appector_0.5.0_all.deb"),
            dict(good, browser_download_url="https://github.com/ell-shad/appector/releases/download/v9.9.9/appector_0.5.0_all.deb"),
            dict(good, name="appector_0.5.0_all.deb/../evil"),
            dict(good, name="totally-unrelated.zip"),
            # auto-generated source archives must never look downloadable
            {"name": "appector-v0.5.0.tar.gz",
             "browser_download_url": "https://github.com/ell-shad/appector/archive/refs/tags/v0.5.0.tar.gz"},
        ]
        for attack in attacks:
            with self.subTest(asset=attack):
                result, _urlopen = self._check(self._payload(assets=[attack]))
                self.assertEqual(result["assets"], [])

        result, _urlopen = self._check(self._payload(assets=[good]))
        self.assertEqual(len(result["assets"]), 1)
        asset = result["assets"][0]
        self.assertEqual(asset["name"], "appector_0.5.0_all.deb")
        self.assertEqual(asset["size"], 123)
        self.assertEqual(asset["digest"], "sha256-deadbeef")

    def test_a_non_list_assets_field_is_rejected(self):
        with patch("appector.updater.urlopen") as urlopen:
            urlopen.return_value = _HeaderResponse(
                json.dumps(self._payload(assets="nope")).encode(), {}
            )
            with self.assertRaisesRegex(RuntimeError, "invalid release"):
                check_for_update("0.1.0")


class VerifyChecksumSignatureTests(unittest.TestCase):
    """gpgv-verify SHA256SUMS.asc (roadmap 5.1a): fail closed, never bluff."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sums = self.root / "SHA256SUMS"
        self.sums.write_text("deadbeef appector.deb\n", encoding="utf-8")
        self.signature = self.root / "SHA256SUMS.asc"
        self.signature.write_text("-----BEGIN PGP SIGNATURE-----\n", encoding="utf-8")
        self.keyring = self.root / "keyring.gpg"
        self.keyring.write_bytes(b"\x00binary-keyring")

    def _run(self, **kwargs):
        with patch("appector.updater.subprocess.run", **kwargs) as run:
            status, message = verify_checksum_signature(
                self.sums, self.signature, keyring=self.keyring
            )
        return status, message, run

    def test_a_good_signature_verifies(self):
        status, message, run = self._run(
            return_value=subprocess.CompletedProcess([], 0, "", "")
        )

        self.assertEqual(status, VERIFY_OK)
        self.assertIn("verified", message)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "gpgv")
        self.assertIn(str(self.keyring), argv)
        self.assertIn(str(self.signature), argv)
        self.assertIn(str(self.sums), argv)

    def test_a_bad_signature_fails_closed(self):
        status, message, _run = self._run(
            return_value=subprocess.CompletedProcess(
                [], 1, "", "gpgv: BAD signature from \"Release Key\"\n"
            )
        )

        self.assertEqual(status, VERIFY_FAILED)
        self.assertIn("did not verify", message)
        self.assertIn("Nothing will be installed", message)

    def test_missing_gpgv_falls_back_to_the_release_page(self):
        status, message, _run = self._run(side_effect=FileNotFoundError)

        self.assertEqual(status, VERIFY_UNAVAILABLE)
        self.assertIn("gpgv", message)
        self.assertIn("releases", message)

    def test_a_missing_keyring_falls_back_to_the_release_page(self):
        status, message = verify_checksum_signature(
            self.sums, self.signature, keyring=self.root / "absent.gpg"
        )

        self.assertEqual(status, VERIFY_UNAVAILABLE)
        self.assertIn("keyring", message)
        self.assertIn("releases", message)

    def test_a_hung_or_broken_gpgv_fails_closed(self):
        for failure in (
            subprocess.TimeoutExpired(["gpgv"], 30),
            OSError("exec format error"),
        ):
            with self.subTest(failure=type(failure).__name__):
                status, message, _run = self._run(side_effect=failure)
                self.assertEqual(status, VERIFY_FAILED)
                self.assertIn("will be installed without a valid signature", message)


@unittest.skipUnless(
    shutil.which("gpg") and shutil.which("gpgv"),
    "gpg and gpgv are required for the signature round trip",
)
class ChecksumSignatureRoundTripTests(unittest.TestCase):
    """End to end: a real detached signature verifies through gpgv."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

        self.gnupg = self.root / "gnupg"
        self.gnupg.mkdir(mode=0o700)
        self.env = dict(os.environ, GNUPGHOME=str(self.gnupg))
        result = subprocess.run(
            [
                "gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
                "--passphrase", "", "--quick-generate-key",
                "Appector Test <test@appector.invalid>",
                "default", "default", "never",
            ],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        # The public half, dearmored exactly the way build-deb.sh does it.
        armored = subprocess.run(
            ["gpg", "--batch", "--yes", "--armor", "--export"],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.keyring = self.root / "keyring.gpg"
        with open(self.keyring, "wb") as handle:
            subprocess.run(
                ["gpg", "--batch", "--dearmor"],
                input=armored.encode(),
                stdout=handle,
                check=True,
            )

        self.sums = self.root / "SHA256SUMS"
        self.sums.write_text("deadbeef appector_1.0_all.deb\n", encoding="utf-8")
        self.signature = self.root / "SHA256SUMS.asc"
        result = subprocess.run(
            [
                "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                "--passphrase", "", "--detach-sign", "--armor",
                "--output", str(self.signature), str(self.sums),
            ],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_real_signature_verifies(self):
        status, message = verify_checksum_signature(
            self.sums, self.signature, keyring=self.keyring
        )

        self.assertEqual(status, VERIFY_OK, message)

    def test_a_tampered_manifest_does_not_verify(self):
        self.sums.write_text("cafebabe appector_1.0_all.deb\n", encoding="utf-8")

        status, message = verify_checksum_signature(
            self.sums, self.signature, keyring=self.keyring
        )

        self.assertEqual(status, VERIFY_FAILED, message)

    def test_the_committed_archive_keyring_rejects_a_foreign_signature(self):
        # The shipped keyring must be the one deciding: a signature from
        # any other key fails even though gpgv itself works fine.
        committed = (
            Path(__file__).resolve().parents[1]
            / "apt"
            / "keys"
            / "appector-archive-keyring.asc"
        )
        foreign = self.root / "committed.gpg"
        with open(foreign, "wb") as handle:
            subprocess.run(
                ["gpg", "--batch", "--dearmor"],
                input=committed.read_bytes(),
                stdout=handle,
                check=True,
            )

        status, message = verify_checksum_signature(
            self.sums, self.signature, keyring=foreign
        )

        self.assertEqual(status, VERIFY_FAILED, message)


if __name__ == "__main__":
    unittest.main()
