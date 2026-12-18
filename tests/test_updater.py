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
