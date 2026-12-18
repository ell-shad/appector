"""Release-integrity wiring (roadmap 5.1a).

Two halves of the same guarantee:

- the built package really ships the archive keyring the app gpgv-verifies
  SHA256SUMS.asc against (runs the real scripts/build-deb.sh);
- the release workflow really signs SHA256SUMS and publishes the .asc, so
  the signature cannot silently disappear from a future workflow edit.

The workflow assertions are plain text checks on purpose: a workflow is
data until GitHub runs it, and this is the cheapest place to notice that
the signing step or the asset list changed.
"""

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_DEB = REPO_ROOT / "scripts" / "build-deb.sh"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
COMMITTED_KEYRING = REPO_ROOT / "apt" / "keys" / "appector-archive-keyring.asc"
KEYRING_PATH_IN_DEB = "usr/share/keyrings/appector-archive-keyring.gpg"


@unittest.skipUnless(
    shutil.which("dpkg-deb") and shutil.which("gpg"),
    "dpkg-deb and gpg are required to build and inspect the package",
)
class DebShipsArchiveKeyringTests(unittest.TestCase):
    """The package must contain the dearmored, parseable archive key."""

    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, SOURCE_DATE_EPOCH="1700000000")
        result = subprocess.run(
            ["sh", str(BUILD_DEB)],
            env=env,
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"build-deb.sh failed:\n{result.stdout}\n{result.stderr}"
            )
        version_match = re.search(
            r'^__version__ = "([^"]+)"$',
            (REPO_ROOT / "appector" / "__init__.py").read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if version_match is None:
            raise AssertionError("could not read __version__")
        cls.deb = REPO_ROOT / "dist" / f"appector_{version_match.group(1)}_all.deb"
        if not cls.deb.is_file():
            raise AssertionError(f"expected package {cls.deb} was not built")

    def _extracted_keyring(self) -> bytes:
        contents = subprocess.run(
            ["dpkg-deb", "--fsys-tarfile", str(self.deb)],
            capture_output=True,
            check=True,
        ).stdout
        with tarfile.open(fileobj=BytesIO(contents)) as archive:
            for member in archive.getmembers():
                if member.name.removeprefix("./") == KEYRING_PATH_IN_DEB:
                    extracted = archive.extractfile(member)
                    self.assertIsNotNone(extracted)
                    return extracted.read()
        self.fail(f"{KEYRING_PATH_IN_DEB} missing from {self.deb.name}")

    def test_the_package_ships_the_dearmored_archive_keyring(self):
        extracted = self._extracted_keyring()
        self.assertGreater(len(extracted), 0)

        # The reviewable armored key stays the single source of truth:
        # the packaged bytes must be exactly its dearmor.
        dearmored = subprocess.run(
            ["gpg", "--batch", "--dearmor"],
            input=COMMITTED_KEYRING.read_bytes(),
            capture_output=True,
            check=True,
        ).stdout
        self.assertEqual(extracted, dearmored)

    def test_the_shipped_keyring_parses_as_a_public_key(self):
        extracted = self._extracted_keyring()
        with tempfile.TemporaryDirectory() as scratch_dir:
            scratch = Path(scratch_dir) / "keyring.gpg"
            scratch.write_bytes(extracted)
            listing = subprocess.run(
                ["gpg", "--batch", "--show-keys", "--with-colons", str(scratch)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

        fingerprints = [
            line.split(":")[9]
            for line in listing.splitlines()
            if line.startswith("fpr:")
        ]
        committed = subprocess.run(
            ["gpg", "--batch", "--show-keys", "--with-colons",
             str(COMMITTED_KEYRING)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        committed_fingerprints = [
            line.split(":")[9]
            for line in committed.splitlines()
            if line.startswith("fpr:")
        ]
        self.assertTrue(fingerprints)
        self.assertEqual(fingerprints, committed_fingerprints)


class ReleaseWorkflowSigningTests(unittest.TestCase):
    """release.yml must sign SHA256SUMS and publish the detached .asc."""

    @classmethod
    def setUpClass(cls):
        cls.workflow = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    def test_the_publish_job_signs_the_checksum_manifest(self):
        self.assertIn("Sign the release checksums", self.workflow)
        self.assertIn("--detach-sign --armor", self.workflow)
        self.assertIn("--output dist/SHA256SUMS.asc dist/SHA256SUMS", self.workflow)
        # The signing key must stay behind the approval gate.
        self.assertIn("environment: public-release", self.workflow)

    def test_a_release_without_a_signable_key_fails(self):
        # The guard that refuses to publish checksums nobody can verify.
        self.assertIn("refusing to publish a release whose checksums", self.workflow)

    def test_the_signature_is_uploaded_as_a_release_asset(self):
        self.assertIn(
            "dist/SHA256SUMS dist/SHA256SUMS.asc", self.workflow
        )


if __name__ == "__main__":
    unittest.main()
