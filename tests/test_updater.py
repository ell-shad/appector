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
    _parse_apt_policy,
    check_for_update,
    detect_apt_self_update,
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


class AptPolicyParsingTests(unittest.TestCase):
    """Roadmap 5.2: parse `apt-cache policy appector` conservatively."""

    def test_reads_installed_candidate_and_origin(self):
        output = (
            "appector:\n"
            "  Installed: 0.4.2\n"
            "  Candidate: 0.5.0\n"
            "  Version table:\n"
            " *** 0.4.2 100\n"
            "        100 /var/lib/dpkg/status\n"
            "     0.5.0 500\n"
            "        500 https://ell-shad.github.io/appector stable/main "
            "amd64 Packages\n"
        )

        parsed = _parse_apt_policy(output)

        self.assertEqual(parsed["installed"], "0.4.2")
        self.assertEqual(parsed["candidate"], "0.5.0")
        self.assertTrue(parsed["from_repo"])

    def test_the_local_status_entry_is_not_the_repository(self):
        output = (
            "appector:\n"
            "  Installed: 0.4.2\n"
            "  Candidate: 0.4.2\n"
            "  Version table:\n"
            " *** 0.4.2 100\n"
            "        100 /var/lib/dpkg/status\n"
        )

        parsed = _parse_apt_policy(output)

        self.assertFalse(parsed["from_repo"])

    def test_an_unreleased_candidate_stays_unmatched(self):
        output = (
            "appector:\n"
            "  Installed: 0.4.2\n"
            "  Candidate: (none)\n"
            "  Version table:\n"
            " *** 0.4.2 100\n"
            "        100 /var/lib/dpkg/status\n"
        )

        self.assertIsNone(_parse_apt_policy(output)["candidate"])

    def test_an_epoch_version_round_trips(self):
        output = (
            "appector:\n"
            "  Installed: 1:0.4.2\n"
            "  Candidate: 1:0.5.0\n"
            "  Version table:\n"
            " *** 1:0.4.2 100\n"
            "        100 /var/lib/dpkg/status\n"
            "     1:0.5.0 500\n"
            "        500 https://ell-shad.github.io/appector stable/main "
            "amd64 Packages\n"
        )

        parsed = _parse_apt_policy(output)

        self.assertEqual(parsed["candidate"], "1:0.5.0")
        self.assertTrue(parsed["from_repo"])


class AptSelfUpdateDetectionTests(unittest.TestCase):
    """Roadmap 5.2: local-only detection that never guesses."""

    POLICY_NEWER = (
        "appector:\n"
        "  Installed: 0.4.2\n"
        "  Candidate: 0.5.0\n"
        "  Version table:\n"
        " *** 0.4.2 100\n"
        "        100 /var/lib/dpkg/status\n"
        "     0.5.0 500\n"
        "        500 https://ell-shad.github.io/appector stable/main "
        "amd64 Packages\n"
    )
    POLICY_CURRENT = (
        "appector:\n"
        "  Installed: 0.5.0\n"
        "  Candidate: 0.5.0\n"
        "  Version table:\n"
        " *** 0.5.0 100\n"
        "        100 /var/lib/dpkg/status\n"
    )
    POLICY_FOREIGN = (
        "appector:\n"
        "  Installed: 0.4.2\n"
        "  Candidate: 0.5.0\n"
        "  Version table:\n"
        " *** 0.4.2 100\n"
        "        100 /var/lib/dpkg/status\n"
        "     0.5.0 500\n"
        "        500 http://mirror.example.org/appector stable/main "
        "amd64 Packages\n"
    )
    POLICY_NOT_INSTALLED = (
        "appector:\n"
        "  Installed: (none)\n"
        "  Candidate: 0.5.0\n"
        "  Version table:\n"
        "     0.5.0 500\n"
        "        500 https://ell-shad.github.io/appector stable/main "
        "amd64 Packages\n"
    )

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.apt_root = Path(scratch.name)
        (self.apt_root / "sources.list.d").mkdir()
        patcher = patch("appector.updater._APT_ROOT", self.apt_root)
        patcher.start()
        self.addCleanup(patcher.stop)
        which = patch(
            "appector.updater.shutil.which", return_value="/usr/bin/apt-cache"
        )
        which.start()
        self.addCleanup(which.stop)

    def _configure_source(self, text=None):
        (self.apt_root / "sources.list.d" / "appector.list").write_text(
            text
            if text is not None
            else "deb [signed-by=/etc/apt/keyrings/appector-archive-keyring.asc] "
            "https://ell-shad.github.io/appector stable main\n",
            encoding="utf-8",
        )

    def _detect(self, output, returncode=0, error=None):
        if error is not None:
            with patch("appector.updater.subprocess.run", side_effect=error):
                return detect_apt_self_update()
        result = subprocess.CompletedProcess([], returncode, output, "")
        with patch("appector.updater.subprocess.run", return_value=result):
            return detect_apt_self_update()

    def test_a_newer_version_from_the_signed_repo_is_offered(self):
        self._configure_source()

        found = self._detect(self.POLICY_NEWER)

        self.assertTrue(found["available"])
        self.assertEqual(found["installed"], "0.4.2")
        self.assertEqual(found["candidate"], "0.5.0")

    def test_an_up_to_date_install_is_not_offered(self):
        self._configure_source()

        found = self._detect(self.POLICY_CURRENT)

        self.assertFalse(found["available"])

    def test_a_newer_version_from_another_source_is_not_offered(self):
        # The signed repo is the trust anchor: a mirror we do not ship
        # the key for must not be able to drive the install path.
        self._configure_source()

        found = self._detect(self.POLICY_FOREIGN)

        self.assertFalse(found["available"])

    def test_an_unconfigured_source_never_reaches_apt_cache(self):
        # Detection short-circuits: no apt-cache run at all.
        run = patch("appector.updater.subprocess.run")
        mocked = run.start()
        self.addCleanup(run.stop)

        self.assertIsNone(detect_apt_self_update())

        mocked.assert_not_called()

    def test_a_commented_out_source_does_not_count(self):
        self._configure_source(
            "# deb [signed-by=...] https://ell-shad.github.io/appector "
            "stable main\n"
        )

        self.assertIsNone(detect_apt_self_update())

    def test_deb822_sources_format_is_supported(self):
        (self.apt_root / "sources.list.d" / "appector.sources").write_text(
            "Types: deb\n"
            "URIs: https://ell-shad.github.io/appector\n"
            "Suites: stable\n"
            "Components: main\n"
            "Signed-By: /etc/apt/keyrings/appector-archive-keyring.asc\n",
            encoding="utf-8",
        )
        with patch(
            "appector.updater.subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, self.POLICY_CURRENT, ""
            ),
        ):
            found = detect_apt_self_update()

        self.assertIsNotNone(found)

    def test_a_not_installed_package_is_not_an_apt_upgrade(self):
        # Running from a source checkout: there is nothing to upgrade.
        self._configure_source()

        found = self._detect(self.POLICY_NOT_INSTALLED)

        self.assertIsNone(found)

    def test_a_missing_apt_cache_is_no_answer(self):
        self._configure_source()
        with patch("appector.updater.shutil.which", return_value=None):
            self.assertIsNone(detect_apt_self_update())

    def test_failing_commands_and_errors_are_no_answers(self):
        self._configure_source()

        self.assertIsNone(self._detect("", returncode=100))
        self.assertIsNone(self._detect("", error=OSError("boom")))
        self.assertIsNone(
            self._detect("", error=subprocess.TimeoutExpired(["apt-cache"], 15))
        )

    def test_detection_runs_no_privileged_commands(self):
        # R4 §5.2: zero new privileged code — detection reads dpkg status
        # and the cached lists only, never sudo/pkexec/dpkg --install.
        self._configure_source()
        seen = []

        def _record(argv, **kwargs):
            seen.append(list(argv))
            if argv[0] == "dpkg":
                # dpkg --validate-version, used by the in-process compare.
                return subprocess.CompletedProcess([], 0, "", "")
            return subprocess.CompletedProcess([], 0, self.POLICY_NEWER, "")

        with patch("appector.updater.subprocess.run", side_effect=_record):
            detect_apt_self_update()

        self.assertTrue(seen)
        for argv in seen:
            self.assertIn(argv[0], ("apt-cache", "dpkg"))
            if argv[0] == "dpkg":
                self.assertIn(argv[1], ("--validate-version", "--compare-versions"))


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
