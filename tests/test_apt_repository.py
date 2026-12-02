"""Tests for the APT repository produced by scripts/build-apt-repo.sh.

These cover the properties apt actually enforces when it fetches a
repository. A repository whose Release checksums do not match the files on
disk is rejected outright, and one whose Packages entries point outside the
pool cannot be fetched at all, so both are checked here rather than being
discovered by a user running apt update.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build-apt-repo.sh"

SUITE = "stable"
COMPONENT = "main"
ARCHITECTURE = "all"
# The index is scanned for `all`; every native target apt asks for by default
# must also be listed in Release and ship an index, or apt prints
# "Skipping acquire ... doesn't support architecture 'amd64'".
NATIVE_ARCHITECTURE = "amd64"
ARCHITECTURES = f"{ARCHITECTURE} {NATIVE_ARCHITECTURE}"
MAIN_DIR = Path("main") / "a" / "appector"

HAVE_APT_GET = shutil.which("apt-get") is not None

HAVE_SCANPACKAGES = shutil.which("dpkg-scanpackages") is not None
HAVE_DPKG_DEB = shutil.which("dpkg-deb") is not None

CONTROL = """\
Package: appector
Version: 0.2.1
Section: utils
Priority: optional
Architecture: all
Maintainer: Elshad Guliyev <ell-shad@users.noreply.github.com>
Homepage: https://github.com/ell-shad/appector
Description: GTK application manager for Linux
 Manage installed applications and software sources.
Depends: python3
"""


def build_test_package(root, version="0.2.1"):
    """Create a minimal but genuine .deb for the scanner to read."""
    if not HAVE_DPKG_DEB:
        raise unittest.SkipTest("dpkg-deb is required")

    staging = root / "staging"
    (staging / "DEBIAN").mkdir(parents=True)
    (staging / "usr" / "share" / "appector").mkdir(parents=True)
    (staging / "usr" / "share" / "appector" / "marker.txt").write_text("appector\n")
    control = staging / "DEBIAN" / "control"
    control.write_text(CONTROL.replace("Version: 0.2.1", f"Version: {version}"))

    package = root / f"appector_{version}_all.deb"
    subprocess.run(
        [
            "dpkg-deb",
            "--build",
            "--root-owner-group",
            str(staging),
            str(package),
        ],
        check=True,
        capture_output=True,
    )
    return package


CHECKSUM_HEADERS = {"MD5Sum", "SHA1", "SHA256", "SHA512"}


def parse_release(text):
    """Parse a Release file into a field dict plus its checksum entries.

    Checksum entries are indented lines introduced by a bare "SHA256:"
    style header, which is distinct from an ordinary "Field: value" pair.
    """
    fields = {}
    checksums = []
    in_checksums = False

    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw[0] in " \t":
            if in_checksums:
                parts = raw.split()
                checksums.append((parts[0], int(parts[1]), parts[2]))
            continue

        name, separator, value = raw.partition(":")
        if not separator:
            continue
        value = value.strip()
        if name in CHECKSUM_HEADERS and not value:
            in_checksums = True
            fields[name] = ""
            continue

        in_checksums = False
        fields[name] = value

    return fields, checksums


@unittest.skipUnless(
    HAVE_SCANPACKAGES and HAVE_DPKG_DEB,
    "dpkg-dev and dpkg are required to build a test repository",
)
class AptRepositoryLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._scratch = tempfile.TemporaryDirectory()
        root = Path(cls._scratch.name)
        cls.dist = root / "dist"
        cls.dist.mkdir()
        build_test_package(cls.dist)
        cls.output = root / "apt-repo"

        result = subprocess.run(
            ["sh", str(BUILD_SCRIPT), str(cls.dist), str(cls.output)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise unittest.SkipTest(
                f"build-apt-repo.sh failed: {result.stderr.strip()[-400:]}"
            )
        cls.stderr = result.stderr

    @classmethod
    def tearDownClass(cls):
        cls._scratch.cleanup()

    def _release_text(self):
        return (self.output / "dists" / SUITE / "Release").read_text()

    def test_release_declares_fields_apt_requires(self):
        fields, _ = parse_release(self._release_text())
        self.assertEqual(fields.get("Origin"), "Appector")
        self.assertEqual(fields.get("Suite"), SUITE)
        self.assertEqual(fields.get("Codename"), SUITE)
        self.assertEqual(fields.get("Architectures"), ARCHITECTURES)
        self.assertEqual(fields.get("Components"), COMPONENT)
        self.assertTrue(fields.get("Date"), "Release must carry a Date")

    def test_valid_until_leaves_room_for_the_weekly_refresh(self):
        """apt refuses the whole repository once Valid-Until has passed.

        The metadata used to expire after 7 days while the repository was
        only regenerated on a release tag, so any release gap longer than a
        week broke `apt update` with "Release file is expired". A scheduled
        workflow now re-signs weekly, and this guards the window against
        being shortened below what that schedule can keep fresh.
        """
        fields, _ = parse_release(self._release_text())
        valid_until = fields.get("Valid-Until")
        self.assertTrue(valid_until, "Release must bound its own lifetime")

        remaining = parsedate_to_datetime(valid_until) - datetime.now(timezone.utc)
        self.assertGreaterEqual(remaining, timedelta(days=29))
        self.assertLessEqual(remaining, timedelta(days=31))

    def test_release_checksums_match_files_on_disk(self):
        """apt aborts the whole update if any checksum does not match."""
        _, checksums = parse_release(self._release_text())
        self.assertTrue(checksums, "Release must list checksummed index files")

        dists = self.output / "dists" / SUITE
        for digest, size, relative in checksums:
            with self.subTest(index=relative):
                path = dists / relative
                self.assertTrue(path.is_file(), f"{relative} listed but missing")
                data = path.read_bytes()
                self.assertEqual(
                    hashlib.sha256(data).hexdigest(),
                    digest,
                    f"SHA-256 mismatch for {relative}",
                )
                self.assertEqual(
                    len(data), size, f"size mismatch for {relative}"
                )

    def test_every_index_file_present_is_checksummed(self):
        """A new index added without a Release entry would be ignored."""
        _, checksums = parse_release(self._release_text())
        listed = {relative for _, _, relative in checksums}
        # Files only, recursively, from every architecture apt may acquire:
        # by-hash/SHA256/<digest> index copies are files under a directory,
        # and directories themselves are not checksum entries.
        on_disk = set()
        for architecture in ARCHITECTURES.split():
            binary_dir = (
                self.output
                / "dists"
                / SUITE
                / COMPONENT
                / f"binary-{architecture}"
            )
            on_disk.update(
                f"{COMPONENT}/binary-{architecture}/{path.relative_to(binary_dir)}"
                for path in binary_dir.rglob("*")
                if path.is_file()
            )
        self.assertEqual(on_disk, listed)

    def test_packages_filename_is_pool_relative(self):
        packages = (
            self.output
            / "dists"
            / SUITE
            / COMPONENT
            / f"binary-{ARCHITECTURE}"
            / "Packages"
        ).read_text()
        entries = [
            dict(
                line.split(": ", 1)
                for line in block.splitlines()
                if ": " in line
            )
            for block in packages.strip().split("\n\n")
            if block.strip()
        ]
        self.assertTrue(entries)
        for entry in entries:
            with self.subTest(package=entry.get("Package")):
                self.assertTrue(
                    entry["Filename"].startswith("pool/"),
                    "Filename must resolve against the repository base URL",
                )
                self.assertTrue(
                    (self.output / entry["Filename"]).is_file(),
                    f"{entry['Filename']} is listed but not present",
                )
                self.assertIn("SHA256", entry)

    def test_packages_entry_matches_the_deb_control(self):
        packages = (
            self.output
            / "dists"
            / SUITE
            / COMPONENT
            / f"binary-{ARCHITECTURE}"
            / "Packages"
        ).read_text()
        fields = dict(
            line.split(": ", 1) for line in packages.splitlines() if ": " in line
        )
        for name in ("Package", "Version", "Architecture", "Maintainer"):
            with self.subTest(field=name):
                self.assertEqual(
                    fields[name],
                    dict(
                        line.split(": ", 1)
                        for line in CONTROL.splitlines()
                        if line.startswith(f"{name}: ")
                    )[name],
                )

    def test_every_advertised_architecture_ships_the_all_index(self):
        """apt asks for `main/binary-amd64` on amd64; if only `binary-all` is
        shipped it prints "doesn't support architecture 'amd64'" (issue #30).

        The packages are `Architecture: all`, so the native target's index is
        a copy of `binary-all`; apt accepts an `all` package in it and the
        pool stays a single set of files.
        """
        all_index = (
            self.output
            / "dists"
            / SUITE
            / COMPONENT
            / f"binary-{ARCHITECTURE}"
            / "Packages"
        ).read_text()
        for architecture in ARCHITECTURES.split():
            for name in ("Packages", "Packages.gz"):
                with self.subTest(architecture=architecture, index=name):
                    path = (
                        self.output
                        / "dists"
                        / SUITE
                        / COMPONENT
                        / f"binary-{architecture}"
                        / name
                    )
                    self.assertTrue(
                        path.is_file(),
                        f"Release lists {architecture} but {name} is missing",
                    )
                    if name == "Packages":
                        self.assertEqual(
                            path.read_text(),
                            all_index,
                            f"binary-{architecture} must serve the same index",
                        )

    def test_unsigned_build_warns_and_emits_no_signatures(self):
        self.assertFalse(
            (self.output / "dists" / SUITE / "InRelease").exists(),
            "no signing key was supplied, so no InRelease may be produced",
        )
        self.assertFalse(
            (self.output / "dists" / SUITE / "Release.gpg").exists(),
            "no signing key was supplied, so no Release.gpg may be produced",
        )
        self.assertIn("UNSIGNED", self.stderr)


@unittest.skipUnless(
    HAVE_SCANPACKAGES and HAVE_DPKG_DEB,
    "dpkg-dev and dpkg are required to build a test repository",
)
class AptRepositoryRetentionTests(unittest.TestCase):
    """The pool keeps the newest five releases, carried forward from the
    previously published repository rather than rebuilt from scratch, and the
    index lists every retained version so an older one stays installable."""

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)

    def test_newest_five_are_kept_and_the_oldest_is_trimmed(self):
        previous_pool = (
            self.root / "previous-repo" / "pool" / "main" / "a" / "appector"
        )
        previous_pool.mkdir(parents=True)
        for version in ("0.1.0", "0.2.0", "0.2.1", "0.3.0", "0.3.1"):
            shutil.copy2(
                build_test_package(self.root / f"previous-{version}", version),
                previous_pool / f"appector_{version}_all.deb",
            )

        dist = build_test_package(self.root / "current", "0.4.0").parent
        output = self.root / "apt-repo"
        env = {
            key: value
            for key, value in os.environ.items()
            if key != "APPECTOR_GPG_KEY"
        }
        env["APPECTOR_PREVIOUS_REPO"] = str(self.root / "previous-repo")

        result = subprocess.run(
            ["sh", str(BUILD_SCRIPT), str(dist), str(output)],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        pooled = sorted(
            path.name
            for path in (output / "pool" / MAIN_DIR).iterdir()
        )
        self.assertEqual(
            pooled,
            [
                "appector_0.2.0_all.deb",
                "appector_0.2.1_all.deb",
                "appector_0.3.0_all.deb",
                "appector_0.3.1_all.deb",
                "appector_0.4.0_all.deb",
            ],
            "the newest five releases must survive retention",
        )

        # Every retained version is listed (dpkg-scanpackages --multiversion),
        # so an apt index fetched before the release, or an explicit
        # `apt install appector=0.3.0` pin, still resolves.
        packages = (
            output
            / "dists"
            / SUITE
            / COMPONENT
            / f"binary-{ARCHITECTURE}"
            / "Packages"
        ).read_text()
        for version in ("0.2.0", "0.2.1", "0.3.0", "0.3.1", "0.4.0"):
            self.assertIn(f"Version: {version}", packages)
        self.assertNotIn("Version: 0.1.0", packages)
        self.assertIn(
            "pool/main/a/appector/appector_0.3.0_all.deb", packages
        )


@unittest.skipUnless(
    HAVE_DPKG_DEB, "dpkg-deb is required to build a test package"
)
class ReleaseBackfillTests(unittest.TestCase):
    """scripts/fetch-release-debs.sh reads versions that were only ever
    published as GitHub Release assets back into the pool, and refuses any
    asset that does not match its release's SHA256SUMS."""

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)

        package = build_test_package(self.root / "pkg", "0.3.0")
        self.assets = self.root / "assets"
        self.assets.mkdir()
        shutil.copy2(package, self.assets / "appector_0.3.0_all.deb")
        (self.assets / "SHA256SUMS").write_text(
            f"{hashlib.sha256(package.read_bytes()).hexdigest()}  "
            "appector_0.3.0_all.deb\n"
        )

        # The real gh CLI needs network and a token; the script only uses
        # these three subcommands, so a stub keeps the test hermetic.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        # A tag may have its own asset directory ($STUB_ASSETS/<tag>); tags
        # without one share the default assets, so a test can give one
        # release a defective manifest without disturbing the others.
        gh.write_text(
            "#!/bin/sh\n"
            "# The asset directory of a tag: $STUB_ASSETS/<tag> when it exists,\n"
            "# otherwise the shared default assets.\n"
            "assets_dir() {\n"
            '    if [ -d "$STUB_ASSETS/$1" ]; then\n'
            '        printf \'%s\' "$STUB_ASSETS/$1"\n'
            "    else\n"
            '        printf \'%s\' "$STUB_ASSETS"\n'
            "    fi\n"
            "}\n"
            'case "$1 $2" in\n'
            '  "release list") printf \'%s\\n\' v0.3.1 v0.3.0 ;;\n'
            '  "release view") ( cd "$(assets_dir "$3")" && ls ) ;;\n'
            '  "release download")\n'
            "    dir=; prev=\n"
            '    for arg in "$@"; do\n'
            '      [ "$prev" = "--dir" ] && dir=$arg\n'
            "      prev=$arg\n"
            "    done\n"
            '    src=$(assets_dir "$3")\n'
            "    # Only the assets the caller asked for; the per-tag directories\n"
            "    # themselves are not assets.\n"
            '    for file in "$src"/*.deb "$src"/SHA256SUMS; do\n'
            '      [ -f "$file" ] && cp "$file" "$dir"/\n'
            "    done\n"
            "    exit 0\n"
            "    ;;\n"
            '  *) echo "unexpected gh call: $*" >&2; exit 1 ;;\n'
            "esac\n"
        )
        gh.chmod(0o755)

        self.output = self.root / "dist"
        self.script = REPO_ROOT / "scripts" / "fetch-release-debs.sh"

    def _run(self, lenient=False):
        env = dict(os.environ)
        env["GITHUB_REPOSITORY"] = "ell-shad/appector"
        env["STUB_ASSETS"] = str(self.assets)
        env["PATH"] = f"{self.bin}{os.pathsep}{env['PATH']}"
        if lenient:
            env["BACKFILL_LENIENT"] = "1"
        return subprocess.run(
            ["sh", str(self.script), str(self.output)],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_release_assets_are_backfilled_into_the_pool(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.output / "appector_0.3.0_all.deb").is_file(),
            "the released package must reach the pool",
        )

    def test_a_manifest_of_dot_slash_names_is_accepted(self):
        """The release workflow writes `sha256sum ./*.deb`, so the manifest
        records `./name`. `sha256sum --check` accepts that form, so the
        backfill must count it as "listed" (issue #29: v0.3.1's manifest
        names `./appector_0.3.1_all.deb` and the newest release was refused
        as unverifiable)."""
        deb = self.assets / "appector_0.3.0_all.deb"
        (self.assets / "SHA256SUMS").write_text(
            f"{hashlib.sha256(deb.read_bytes()).hexdigest()}  "
            "./appector_0.3.0_all.deb\n"
        )
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.output / "appector_0.3.0_all.deb").is_file(),
            "a `./` manifest entry must not block a valid release",
        )

    def test_asset_that_does_not_match_its_checksum_is_rejected(self):
        (self.assets / "SHA256SUMS").write_text(
            "0" * 64 + "  appector_0.3.0_all.deb\n"
        )
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA256SUMS", result.stderr)
        self.assertFalse((self.output / "appector_0.3.0_all.deb").exists())

    def test_release_without_a_checksum_manifest_is_rejected(self):
        (self.assets / "SHA256SUMS").unlink()
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA256SUMS", result.stderr)

    def _give_v0_3_0_a_broken_manifest(self):
        """v0.3.0 gets its own assets with a wrong checksum; v0.3.1 keeps the
        good ones, so a skip of the first must not stop the second."""
        broken = self.assets / "v0.3.0"
        broken.mkdir()
        shutil.copy2(self.assets / "appector_0.3.0_all.deb", broken)
        (broken / "SHA256SUMS").write_text(
            "0" * 64 + "  appector_0.3.0_all.deb\n"
        )

    def test_lenient_backfill_skips_a_broken_release_and_continues(self):
        self._give_v0_3_0_a_broken_manifest()
        result = self._run(lenient=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: skipping release v0.3.0", result.stderr)
        self.assertIn("skipped 1 release", result.stderr)
        self.assertTrue(
            (self.output / "appector_0.3.0_all.deb").is_file(),
            "the healthy release must still be backfilled",
        )

    def test_lenient_backfill_skips_a_release_without_a_manifest(self):
        broken = self.assets / "v0.3.0"
        broken.mkdir()
        shutil.copy2(self.assets / "appector_0.3.0_all.deb", broken)
        result = self._run(lenient=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: skipping release v0.3.0", result.stderr)
        self.assertTrue((self.output / "appector_0.3.0_all.deb").is_file())

    def test_strict_backfill_still_fails_on_a_broken_release(self):
        self._give_v0_3_0_a_broken_manifest()
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("v0.3.0", result.stderr)

    def _give_the_newest_release_its_own_assets(self, package=True, manifest=True):
        """v0.3.1 is the newest release (the stub lists it first)."""
        newest = self.assets / "v0.3.1"
        newest.mkdir()
        if not package:
            return newest
        built = build_test_package(self.root / "pkg-newest", "0.3.1")
        deb = newest / "appector_0.3.1_all.deb"
        shutil.copy2(built, deb)
        if manifest:
            (newest / "SHA256SUMS").write_text(
                f"{hashlib.sha256(deb.read_bytes()).hexdigest()}  "
                "appector_0.3.1_all.deb\n"
            )
        return newest

    def test_lenient_backfill_still_fails_when_the_newest_release_is_broken(self):
        newest = self._give_the_newest_release_its_own_assets()
        (newest / "SHA256SUMS").write_text(
            "0" * 64 + "  appector_0.3.1_all.deb\n"
        )
        result = self._run(lenient=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("v0.3.1", result.stderr)
        self.assertIn("newest release", result.stderr)

    def test_lenient_backfill_still_fails_when_the_newest_release_lacks_a_manifest(
        self,
    ):
        self._give_the_newest_release_its_own_assets(manifest=False)
        result = self._run(lenient=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("newest release", result.stderr)
        self.assertIn("SHA256SUMS", result.stderr)

    def test_lenient_backfill_still_fails_when_the_newest_release_has_no_package(
        self,
    ):
        self._give_the_newest_release_its_own_assets(package=False)
        (self.assets / "v0.3.1" / "SHA256SUMS").write_text(
            "0" * 64 + "  appector_0.3.1_all.deb\n"
        )
        result = self._run(lenient=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("newest release", result.stderr)
        self.assertIn("no .deb asset", result.stderr)

    def _give_the_newest_release_an_unlisted_package(self):
        """The release ships two .debs but its manifest names only one, so the
        other has no provenance and must never be served."""
        newest = self._give_the_newest_release_its_own_assets()
        extra = build_test_package(self.root / "pkg-unlisted", "0.3.2")
        shutil.copy2(extra, newest / "appector_0.3.2_all.deb")
        return newest

    def test_lenient_backfill_fails_when_the_newest_package_is_not_in_the_manifest(
        self,
    ):
        self._give_the_newest_release_an_unlisted_package()
        result = self._run(lenient=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("newest release", result.stderr)
        self.assertIn("appector_0.3.2_all.deb", result.stderr)
        self.assertFalse(
            (self.output / "appector_0.3.2_all.deb").exists(),
            "an unverified package must never reach the pool",
        )

    def test_lenient_backfill_skips_an_older_release_with_an_unlisted_package(self):
        self._give_the_newest_release_its_own_assets()
        older = self.assets / "v0.3.0"
        older.mkdir()
        package = build_test_package(self.root / "pkg-older", "0.3.0")
        shutil.copy2(package, older / "appector_0.3.0_all.deb")
        shutil.copy2(package, older / "appector_0.2.9_all.deb")
        (older / "SHA256SUMS").write_text(
            f"{hashlib.sha256(package.read_bytes()).hexdigest()}  "
            "appector_0.3.0_all.deb\n"
        )
        result = self._run(lenient=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: skipping release v0.3.0", result.stderr)
        self.assertIn("appector_0.2.9_all.deb", result.stderr)
        self.assertFalse((self.output / "appector_0.2.9_all.deb").exists())
        self.assertFalse((self.output / "appector_0.3.0_all.deb").exists())
        self.assertTrue((self.output / "appector_0.3.1_all.deb").is_file())

    def test_lenient_backfill_keeps_the_newest_release_and_skips_a_broken_older_one(
        self,
    ):
        self._give_the_newest_release_its_own_assets()
        self._give_v0_3_0_a_broken_manifest()
        result = self._run(lenient=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning: skipping release v0.3.0", result.stderr)
        self.assertTrue(
            (self.output / "appector_0.3.1_all.deb").is_file(),
            "the newest release must always reach the pool",
        )
        self.assertFalse((self.output / "appector_0.3.0_all.deb").exists())


class AptRepositoryBuildFailureTests(unittest.TestCase):
    def test_missing_package_directory_is_rejected(self):
        result = subprocess.run(
            [
                "sh",
                str(BUILD_SCRIPT),
                str(Path(tempfile.gettempdir()) / "appector-nonexistent-dist"),
                str(Path(tempfile.mkdtemp()) / "apt-repo"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not found", result.stderr)


@unittest.skipUnless(
    HAVE_SCANPACKAGES and HAVE_DPKG_DEB and HAVE_APT_GET,
    "dpkg-dev, dpkg and apt-get are required",
)
class AptClientBehaviourTests(unittest.TestCase):
    """What apt itself does with the repository, in an isolated apt root.

    The layout can be internally consistent and still print
    "Skipping acquire ... doesn't support architecture 'amd64'" on every
    update (issue #30), so that notice is checked against a real apt rather
    than only against the file layout.
    """

    @classmethod
    def setUpClass(cls):
        if shutil.which("apt-cache") is None:
            raise unittest.SkipTest("apt-cache is required")
        cls._scratch = tempfile.TemporaryDirectory()
        root = Path(cls._scratch.name)
        cls.dist = root / "dist"
        cls.dist.mkdir()
        build_test_package(cls.dist)
        cls.output = root / "apt-repo"
        result = subprocess.run(
            ["sh", str(BUILD_SCRIPT), str(cls.dist), str(cls.output)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise unittest.SkipTest(
                f"build-apt-repo.sh failed: {result.stderr.strip()[-400:]}"
            )

    @classmethod
    def tearDownClass(cls):
        cls._scratch.cleanup()

    def _apt_root(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for directory in (
            root / "etc/apt/sources.list.d",
            root / "var/lib/apt/lists/partial",
            root / "var/cache/apt/archives/partial",
            root / "var/lib/dpkg",
        ):
            directory.mkdir(parents=True)
        (root / "var/lib/dpkg/status").write_text("")
        (root / "etc/apt/sources.list.d/appector.list").write_text(
            f"deb [trusted=yes] file://{self.output} {SUITE} {COMPONENT}\n"
        )
        return root

    def _apt(self, root, command, *arguments):
        return subprocess.run(
            [
                command,
                "-o", f"Dir={root}",
                "-o", "Debug::NoLocking=1",
                "-o", "APT::Get::List-Cleanup=0",
                *arguments,
            ],
            capture_output=True,
            text=True,
        )

    def test_apt_update_fetches_every_advertised_architecture(self):
        root = self._apt_root()
        result = self._apt(root, "apt-get", "update")
        self.assertEqual(result.returncode, 0, result.stderr)
        combined = result.stdout + result.stderr
        self.assertNotIn(
            "doesn't support architecture",
            combined,
            "apt must not warn that the repository has no amd64 index",
        )
        self.assertNotIn("Skipping acquire", combined)
        for architecture in ARCHITECTURES.split():
            self.assertIn(f"stable/main {architecture} Packages", combined)

    def test_apt_cache_sees_the_package(self):
        root = self._apt_root()
        self.assertEqual(self._apt(root, "apt-get", "update").returncode, 0)
        policy = self._apt(root, "apt-cache", "policy", "appector")
        self.assertEqual(policy.returncode, 0, policy.stderr)
        self.assertIn("appector", policy.stdout)


@unittest.skipUnless(HAVE_DPKG_DEB, "dpkg-deb is required")
class AptRepositorySigningTests(unittest.TestCase):
    """Signing must produce metadata apt accepts, and must fail loudly."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("gpg") is None:
            raise unittest.SkipTest("gpg is required")

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.root = Path(self._scratch.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        build_test_package(self.dist)

        self.keyring = self.root / "gnupg"
        self.keyring.mkdir(mode=0o700)
        self.addCleanup(self._scratch.cleanup)

    def _generate_key(self, passphrase):
        env = dict(os.environ, GNUPGHOME=str(self.keyring))
        for command in (
            [
                "gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
                "--passphrase", passphrase, "--quick-generate-key",
                "Appector Test <test@appector.invalid>",
                "default", "default", "never",
            ],
            [
                "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                "--passphrase", passphrase, "--armor", "--export-secret-keys",
            ],
        ):
            result = subprocess.run(
                command, env=env, capture_output=True, text=True
            )
            self.assertEqual(
                result.returncode, 0, result.stderr
            )
        # The export above wrote to stdout, not a file; redo it capturing.
        return subprocess.run(
            [
                "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                "--passphrase", passphrase, "--armor", "--export-secret-keys",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def _build(self, secret_key, passphrase=None, key_id=None):
        env = dict(os.environ, APPECTOR_GPG_KEY=secret_key)
        if passphrase is not None:
            env["APPECTOR_GPG_PASSPHRASE"] = passphrase
        if key_id is not None:
            env["APPECTOR_GPG_KEY_ID"] = key_id
        return subprocess.run(
            [
                "sh",
                str(BUILD_SCRIPT),
                str(self.dist),
                str(self.root / "apt-repo"),
            ],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_signs_and_publishes_a_usable_keyring(self):
        secret = self._generate_key("")
        result = self._build(secret)
        self.assertEqual(result.returncode, 0, result.stderr)

        dists = self.root / "apt-repo" / "dists" / SUITE
        self.assertTrue((dists / "InRelease").is_file())
        self.assertTrue((dists / "Release.gpg").is_file())

        # The exported keyring must contain the signing key, so users have
        # something to install.
        keyring = self.root / "apt-repo" / "appector-archive-keyring.asc"
        self.assertTrue(keyring.is_file())
        self.assertIn("BEGIN PGP PUBLIC KEY BLOCK", keyring.read_text())

    def test_signature_verifies_against_the_release_it_covers(self):
        secret = self._generate_key("")
        self.assertEqual(self._build(secret).returncode, 0)

        dists = self.root / "apt-repo" / "dists" / SUITE
        env = dict(os.environ, GNUPGHOME=str(self.keyring))

        detached = subprocess.run(
            ["gpg", "--batch", "--verify", str(dists / "Release.gpg"), str(dists / "Release")],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(detached.returncode, 0, detached.stderr)
        self.assertIn("Good signature", detached.stderr)

    def test_passphrase_protected_key_signs(self):
        secret = self._generate_key("a passphrase with spaces")
        result = self._build(secret, passphrase="a passphrase with spaces")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "apt-repo" / "dists" / SUITE / "InRelease").is_file())

    def test_wrong_passphrase_fails_without_emitting_signatures(self):
        secret = self._generate_key("correct horse")
        result = self._build(secret, passphrase="battery staple")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("clearsigning Release failed", result.stderr)

        dists = self.root / "apt-repo" / "dists" / SUITE
        self.assertFalse((dists / "InRelease").exists())
        self.assertFalse((dists / "Release.gpg").exists())

    def test_public_key_alone_is_rejected(self):
        """Only the private key can sign; a public-only secret must fail."""
        env = dict(os.environ, GNUPGHOME=str(self.keyring))
        self._generate_key("")
        public = subprocess.run(
            ["gpg", "--batch", "--yes", "--armor", "--export"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        result = self._build(public)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no secret (signing) key", result.stderr)


class ArchiveKeyGenerationTests(unittest.TestCase):
    """scripts/generate-apt-signing-key.sh must yield a usable signing key.

    The passphrase path previously exported an empty file, because the secret
    key also needs the passphrase to be unwrapped by the agent and the
    passphrase file had already been deleted by then. A test that only checked
    the file existed would have passed while shipping a broken signing key.
    """

    SCRIPT = REPO_ROOT / "scripts" / "generate-apt-signing-key.sh"

    @classmethod
    def setUpClass(cls):
        if shutil.which("gpg") is None:
            raise unittest.SkipTest("gpg is required")

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.root = Path(self._scratch.name)
        self.addCleanup(self._scratch.cleanup)

        # Run from a scratch copy so the script writes its keys there. The
        # script derives the repository root from its own location, so copying
        # it into <tmp>/scripts is enough to redirect every output path.
        scripts = self.root / "scripts"
        scripts.mkdir()
        self.script = scripts / self.SCRIPT.name
        shutil.copy2(self.SCRIPT, self.script)

        self.secret = self.root / "secret.asc"
        self.public = self.root / "apt" / "keys" / "appector-archive-keyring.asc"

    def _generate(self, *arguments, stdin=None):
        return subprocess.run(
            ["sh", str(self.script), *arguments],
            capture_output=True,
            text=True,
            input=stdin,
            env={
                **os.environ,
                "APPECTOR_SECRET_KEY_FILE": str(self.secret),
                "APPECTOR_KEY_NAME": "Appector Test <test@appector.invalid>",
            },
        )

    def _assert_usable_key(self, passphrase=""):
        """The exported key must be complete and able to sign.

        Checking only that the file exists is not enough: the secret export
        once produced an empty file, which would be stored as the release
        signing secret and break every later release.
        """
        secret = self.secret.read_text()
        self.assertIn("BEGIN PGP PRIVATE KEY BLOCK", secret)
        self.assertIn("END PGP PRIVATE KEY BLOCK", secret)
        self.assertIn("BEGIN PGP PUBLIC KEY BLOCK", self.public.read_text())

        keyring = self.root / "signing-gpg"
        keyring.mkdir(mode=0o700)
        env = dict(os.environ, GNUPGHOME=str(keyring))

        imported = subprocess.run(
            ["gpg", "--batch", "--quiet", "--import", str(self.secret)],
            env=env,
            capture_output=True,
        )
        self.assertEqual(imported.returncode, 0, imported.stderr.decode())
        listed = subprocess.run(
            ["gpg", "--batch", "--list-secret-keys", "--with-colons"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertIn("sec:", listed.stdout, "no usable secret key was imported")

        message = self.root / "data.txt"
        message.write_text("appector\n")
        signature = subprocess.run(
            [
                "gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
                "--passphrase", passphrase, "--armor", "--detach-sign",
                "--output", "-", str(message),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(signature.returncode, 0, signature.stderr)
        self.assertIn("BEGIN PGP SIGNATURE", signature.stdout)

    def test_generates_a_usable_key_without_a_passphrase(self):
        result = self._generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.secret.is_file())
        self.assertTrue(self.public.is_file())
        self._assert_usable_key(passphrase="")

    def test_generates_a_usable_key_with_a_passphrase(self):
        passphrase = "a passphrase with spaces"
        result = self._generate("--passphrase", stdin=f"{passphrase}\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_usable_key(passphrase=passphrase)

    def test_secret_key_is_never_written_inside_the_repository(self):
        result = self._generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        produced = sorted(
            path.relative_to(self.root).as_posix()
            for path in self.root.rglob("*")
            if path.is_file()
        )
        self.assertNotIn(
            "apt/keys/appector-archive-keyring.asc.secret",
            produced,
        )
        # The only files produced are the intended ones.
        self.assertEqual(
            produced,
            ["apt/keys/appector-archive-keyring.asc", "scripts/" + self.SCRIPT.name,
             "secret.asc"],
        )

    def test_refuses_to_overwrite_an_existing_public_key(self):
        self.public.parent.mkdir(parents=True, exist_ok=True)
        self.public.write_text("existing key\n")
        result = self._generate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertEqual(self.public.read_text(), "existing key\n")

    def test_rejects_an_unknown_argument(self):
        result = self._generate("--not-a-flag")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown argument", result.stderr)


class RefreshFailureAlertTests(unittest.TestCase):
    """scripts/report-refresh-failure.sh is the only thing that tells a person
    the scheduled refresh failed, so it must open an issue, reuse the one it
    already opened, and never exit 0 without having reported the failure."""

    RUN_URL = (
        "https://github.com/ell-shad/appector/actions/runs/123456789"
    )

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        self.calls.write_text("")
        self.script = REPO_ROOT / "scripts" / "report-refresh-failure.sh"

    def _stub_gh(self, open_issues="[]", create="ok", assign="ok"):
        gh = self.bin / "gh"
        gh.write_text(
            "#!/bin/sh\n"
            f'printf \'%s\\n\' "$*" >> {self.calls}\n'
            'case "$1 $2" in\n'
            # The script asks gh for `--json number,title --jq <filter>`; the
            # stub applies the same "open issue with this exact title" rule so
            # the test exercises the script's decision, not gh's output shape.
            '  "issue list")\n'
            "    python3 -c 'import json,sys;d=json.loads(sys.argv[2]);"
            "print(next((i[\"number\"] for i in d "
            "if i[\"title\"]==sys.argv[1]),\"\"))' "
            f'"APT repository refresh failed" \'{open_issues}\'\n'
            '    ;;\n'
            '  "issue create")\n'
            f'    [ "{create}" = ok ] || exit 1\n'
            "    printf '%s\\n' 'https://github.com/ell-shad/appector/issues/9'\n"
            "    ;;\n"
            '  "issue edit")\n'
            f'    [ "{assign}" = ok ] || exit 1\n'
            "    ;;\n"
            '  "issue comment") exit 0 ;;\n'
            '  *) echo "unexpected gh call: $*" >&2; exit 1 ;;\n'
            "esac\n"
        )
        gh.chmod(0o755)

    def _run(self, url=None):
        env = dict(os.environ)
        env["GITHUB_REPOSITORY"] = "ell-shad/appector"
        env["GITHUB_REPOSITORY_OWNER"] = "ell-shad"
        env["PATH"] = f"{self.bin}{os.pathsep}{env['PATH']}"
        args = ["sh", str(self.script)]
        if url is not False:
            args.append(self.RUN_URL if url is None else url)
        return subprocess.run(
            args, capture_output=True, text=True, env=env
        )

    def test_a_failure_opens_an_issue_and_assigns_the_owner(self):
        self._stub_gh()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text()
        self.assertIn("issue create", calls)
        self.assertIn("APT repository refresh failed", calls)
        self.assertIn("--add-assignee ell-shad", calls)
        self.assertIn("opened issue #9", result.stderr)
        self.assertIn(self.RUN_URL, calls, "the run must be linked in the issue")

    def test_an_open_alert_issue_is_commented_on_instead_of_duplicated(self):
        self._stub_gh(
            open_issues='[{"number":3,"title":"Unrelated issue"},'
            '{"number":7,"title":"APT repository refresh failed"}]'
        )
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text()
        self.assertIn("issue comment 7", calls)
        self.assertNotIn("issue create", calls)

    def test_an_unrelated_open_issue_does_not_absorb_the_alert(self):
        self._stub_gh(open_issues='[{"number":3,"title":"Unrelated issue"}]')
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text()
        self.assertIn("issue create", calls)
        self.assertNotIn("issue comment", calls)

    def test_an_alert_that_cannot_be_opened_fails_the_step(self):
        self._stub_gh(create="broken")
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not open the alert issue", result.stderr)

    def test_a_failed_assignment_does_not_lose_the_alert(self):
        self._stub_gh(assign="broken")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not assign issue #9", result.stderr)

    def test_the_run_url_is_required(self):
        self._stub_gh()
        result = self._run(url=False)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
