"""Application-data backup/restore (roadmap Phase 6, item 6.4b).

Covers the Layer 2 pipeline end to end without a display: the data
inventory (`scanners.collect_app_data`), the archive step
(`backup.archive_app_data`), the restore step
(`backup.extract_app_data`), the manifest rules for ``app_data`` records
(``backup.validate_backup``) and the restore planner
(``restore.plan_restore``).

Nothing here imports ``gi``, so the whole file runs headless.
"""

import io
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import backup, restore, scanners
from appector.backup import (
    BackupError,
    archive_app_data,
    build_backup,
    extract_app_data,
    validate_backup,
)


def _app(**overrides):
    values = {
        "manager": "Flatpak",
        "package_id": "org.example.App",
        "name": "Example",
        "installation": "user",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class AppDataTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.home = self.root / "home"
        self.home.mkdir()
        home_patcher = patch.object(Path, "home", return_value=self.home)
        home_patcher.start()
        self.addCleanup(home_patcher.stop)

    def flatpak_dir(self, app_id="org.example.App", with_cache=True):
        base = self.home / ".var" / "app" / app_id
        (base / "data").mkdir(parents=True)
        (base / "data" / "notes.txt").write_text("hello", encoding="utf-8")
        if with_cache:
            (base / "cache").mkdir()
            (base / "cache" / "junk").write_text("x" * 100, encoding="utf-8")
        return base

    def snap_common(self, name="mysnap"):
        base = self.home / "snap" / name / "common"
        base.mkdir(parents=True)
        (base / "settings.cfg").write_text("cfg", encoding="utf-8")
        return base


class CollectAppDataTests(AppDataTestCase):
    def test_flatpak_and_snap_directories_are_inventoried(self):
        flatpak = self.flatpak_dir()
        snap = self.snap_common()

        records = scanners.collect_app_data(
            [_app(), _app(manager="Snap", package_id="mysnap", name="MySnap")]
        )

        self.assertEqual(len(records), 2)
        by_manager = {r["manager"]: r for r in records}
        self.assertEqual(by_manager["Flatpak"]["path"], str(flatpak))
        self.assertEqual(by_manager["Flatpak"]["scope"], "user")
        self.assertEqual(by_manager["Flatpak"]["source"], "Flatpak user data")
        self.assertEqual(by_manager["Snap"]["path"], str(snap))
        self.assertIsNone(by_manager["Snap"]["scope"])
        self.assertEqual(by_manager["Snap"]["source"], "Snap user data")

    def test_missing_directories_are_never_recorded(self):
        records = scanners.collect_app_data(
            [_app(package_id="org.absent.App"),
             _app(manager="Snap", package_id="no-such-snap")]
        )
        self.assertEqual(records, [])

    def test_other_managers_are_ignored(self):
        self.flatpak_dir()
        records = scanners.collect_app_data(
            [_app(manager="APT", package_id="firefox"),
             _app(manager="AppImage", package_id="/home/x/App.AppImage")]
        )
        self.assertEqual(records, [])

    def test_a_row_without_an_id_is_ignored(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app(package_id="")])
        self.assertEqual(records, [])

    def test_duplicate_rows_collapse_to_one_record(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app(), _app()])
        self.assertEqual(len(records), 1)

    def test_size_counts_data_but_not_caches(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])
        # "hello" is 5 bytes; the 100-byte cache file is not counted.
        self.assertEqual(records[0]["size"], 5)


class ArchiveAppDataTests(AppDataTestCase):
    def setUp(self):
        super().setUp()
        self.backup_path = self.root / "appector-backup-20261220.json"

    def test_existing_directories_are_archived_with_their_names(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])

        records, warnings = archive_app_data(records, self.backup_path)

        self.assertEqual(warnings, [])
        record = records[0]
        self.assertEqual(record["archive"], "Flatpak-org.example.App.tar.gz")
        self.assertEqual(record["note"], "")
        sidecar = Path(f"{self.backup_path}.data")
        self.assertTrue((sidecar / record["archive"]).is_file())

    def test_a_directory_that_vanished_is_noted_not_fatal(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])
        records[0]["path"] = str(self.home / ".var" / "app" / "gone")

        records, warnings = archive_app_data(records, self.backup_path)

        self.assertEqual(records[0]["archive"], "")
        self.assertIn("no longer exists", records[0]["note"])

    def test_an_oversized_directory_is_refused_with_a_warning(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])
        records[0]["size"] = 1024 * 1024

        records, warnings = archive_app_data(
            records, self.backup_path, max_archive_bytes=512
        )

        self.assertEqual(records[0]["archive"], "")
        self.assertIn("too large", records[0]["note"])
        self.assertEqual(len(warnings), 1)

    def test_the_total_budget_stops_further_archives(self):
        self.flatpak_dir("org.one.App")
        self.flatpak_dir("org.two.App")
        records = scanners.collect_app_data(
            [_app(package_id="org.one.App"), _app(package_id="org.two.App")]
        )
        for record in records:
            record["size"] = 600

        records, warnings = archive_app_data(
            records, self.backup_path, max_total_bytes=1000
        )

        archived = [r for r in records if r["archive"]]
        self.assertEqual(len(archived), 1)
        skipped = [r for r in records if not r["archive"]]
        self.assertEqual(len(skipped), 1)
        self.assertIn("budget", skipped[0]["note"])
        self.assertEqual(len(warnings), 1)

    def test_caches_are_excluded_from_the_archive(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])
        records, _warnings = archive_app_data(records, self.backup_path)

        archive = Path(f"{self.backup_path}.data") / records[0]["archive"]
        with tarfile.open(archive) as tar:
            names = tar.getnames()
        self.assertIn("./data/notes.txt", names)
        self.assertNotIn("./cache", names)
        self.assertNotIn("./cache/junk", names)

    def test_an_unwritable_sidecar_is_reported(self):
        self.flatpak_dir()
        records = scanners.collect_app_data([_app()])

        with patch("tarfile.open", side_effect=OSError("disk full")):
            records, warnings = archive_app_data(records, self.backup_path)

        self.assertEqual(records[0]["archive"], "")
        self.assertIn("disk full", records[0]["note"])
        self.assertEqual(len(warnings), 1)

    def test_the_record_set_survives_manifest_validation(self):
        self.flatpak_dir()
        self.snap_common()
        records = scanners.collect_app_data(
            [_app(), _app(manager="Snap", package_id="mysnap")]
        )
        records, _warnings = archive_app_data(records, self.backup_path)

        payload = build_backup(
            [_app(), _app(manager="Snap", package_id="mysnap")],
            app_data=records,
        )
        validated = validate_backup(payload)

        self.assertEqual(len(validated["app_data"]), 2)
        self.assertIsNone(validated["app_data"][1]["scope"])


class ExtractAppDataTests(AppDataTestCase):
    def setUp(self):
        super().setUp()
        self.backup_path = self.root / "b.json"
        self.flatpak_dir()
        self.records = scanners.collect_app_data([_app()])
        self.records, _warnings = archive_app_data(self.records, self.backup_path)
        self.archive = (
            Path(f"{self.backup_path}.data") / self.records[0]["archive"]
        )
        self.dest = self.home / ".var" / "app" / "org.example.App"
        # The app was purged: the live directory is gone, which is exactly
        # the situation a restore has to repair.
        shutil.rmtree(self.home / ".var")

    def test_a_missing_directory_is_restored(self):
        ok, message = extract_app_data(self.archive, self.dest)

        self.assertTrue(ok)
        self.assertIn("restored", message)
        self.assertTrue((self.dest / "data" / "notes.txt").is_file())
        self.assertFalse((self.dest / "cache").exists())

    def test_an_existing_non_empty_directory_is_left_untouched(self):
        self.dest.mkdir(parents=True)
        (self.dest / "precious").write_text("keep me", encoding="utf-8")

        ok, message = extract_app_data(self.archive, self.dest)

        self.assertTrue(ok)
        self.assertIn("already present", message)
        self.assertEqual((self.dest / "precious").read_text(), "keep me")
        self.assertFalse((self.dest / "data").exists())

    def test_an_empty_existing_directory_is_filled(self):
        self.dest.mkdir(parents=True)

        ok, _message = extract_app_data(self.archive, self.dest)

        self.assertTrue(ok)
        self.assertTrue((self.dest / "data" / "notes.txt").is_file())

    def test_a_missing_archive_is_reported(self):
        ok, message = extract_app_data(self.archive.with_name("gone.tar.gz"),
                                       self.dest)
        self.assertFalse(ok)
        self.assertIn("missing", message)

    def _traversal_archive(self, member_name):
        archive = self.root / "traversal.tar.gz"
        payload = b"pwned"
        info = tarfile.TarInfo(member_name)
        info.size = len(payload)
        with tarfile.open(archive, "w:gz") as tar:
            tar.addfile(info, io.BytesIO(payload))
        return archive

    def test_traversal_members_are_refused(self):
        archive = self._traversal_archive("../evil.txt")
        outside = self.home / "evil.txt"

        ok, _message = extract_app_data(archive, self.dest)

        self.assertFalse(ok)
        self.assertFalse(outside.exists())

    def test_absolute_members_are_refused(self):
        archive = self._traversal_archive("/tmp/evil-abs.txt")

        ok, message = extract_app_data(archive, self.dest)

        self.assertFalse(ok)
        self.assertIn("unsafe path", message)
        self.assertFalse(Path("/tmp/evil-abs.txt").exists())


class AppDataValidationTests(unittest.TestCase):
    def _record(self, **overrides):
        record = {
            "name": "Example",
            "manager": "Flatpak",
            "scope": "user",
            "package_id": "org.example.App",
            "path": "/home/user/.var/app/org.example.App",
            "size": 10,
            "exclude_caches": True,
            "source": "Flatpak user data",
            "archive": "Flatpak-org.example.App.tar.gz",
            "note": "",
        }
        record.update(overrides)
        return record

    def _payload(self, records):
        return {
            "schema": backup.BACKUP_SCHEMA,
            "kind": backup.BACKUP_KIND,
            "created_at": "2026-12-20T00:00:00+00:00",
            "appector_version": "0.4.2",
            "host": {"os_release_id": "ubuntu", "arch": "amd64"},
            "settings": {},
            "marks": [],
            "apps": [],
            "appimage_launchers": [],
            "app_data": records,
        }

    def test_a_snap_record_without_a_scope_is_accepted(self):
        validated = validate_backup(
            self._payload([self._record(manager="Snap", scope=None,
                                        package_id="mysnap")])
        )
        self.assertIsNone(validated["app_data"][0]["scope"])

    def test_a_non_text_scope_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(self._payload([self._record(scope=5)]))

    def test_a_negative_size_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(self._payload([self._record(size=-1)]))

    def test_a_boolean_size_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(self._payload([self._record(size=True)]))

    def test_a_non_boolean_exclude_caches_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(self._payload([self._record(exclude_caches="yes")]))

    def test_an_unsafe_archive_name_is_refused(self):
        for name in ("../evil.tar.gz", "/abs.tar.gz", "a/b.tar.gz",
                     "name with space.tar.gz", "x.tar", ""):
            with self.subTest(name=name):
                record = self._record(archive=name)
                if name == "":
                    # An empty archive is legal: the record simply has no
                    # bytes (see the note field).
                    validated = validate_backup(self._payload([record]))
                    self.assertEqual(validated["app_data"][0]["archive"], "")
                else:
                    with self.assertRaises(BackupError):
                        validate_backup(self._payload([record]))

    def test_a_duplicate_archive_name_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(
                self._payload([self._record(), self._record()])
            )

    def test_an_overlong_note_is_refused(self):
        with self.assertRaises(BackupError):
            validate_backup(self._payload([self._record(note="x" * 513)]))

    def test_legacy_extra_paths_are_dropped_not_fatal(self):
        validated = validate_backup(
            self._payload([self._record(extra_paths=["/nowhere"])])
        )
        self.assertNotIn("extra_paths", validated["app_data"][0])


class PlanRestoreAppDataTests(AppDataTestCase):
    def setUp(self):
        super().setUp()
        self.backup_path = self.root / "b.json"
        self.flatpak_dir()
        self.records = scanners.collect_app_data([_app()])
        self.records, _warnings = archive_app_data(self.records, self.backup_path)

    def test_the_archive_becomes_an_app_data_group(self):
        groups, warnings, errors = restore.plan_restore(
            [], app_data=self.records, backup_path=str(self.backup_path)
        )

        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["manager"], "AppData")
        self.assertEqual(len(group["paths"]), 1)
        self.assertEqual(group["destinations"], [self.records[0]["path"]])
        self.assertIsNone(group["plan"])

    def test_a_record_without_an_archive_warns_and_is_skipped(self):
        records = [dict(self.records[0], archive="", note="too large")]

        groups, warnings, errors = restore.plan_restore(
            [], app_data=records, backup_path=str(self.backup_path)
        )

        self.assertEqual(errors, [])
        self.assertEqual(groups, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("too large", warnings[0])

    def test_a_destination_outside_the_home_is_refused(self):
        records = [dict(self.records[0], path="/etc/evil")]

        groups, warnings, errors = restore.plan_restore(
            [], app_data=records, backup_path=str(self.backup_path)
        )

        self.assertEqual(errors, [])
        self.assertEqual(groups, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("outside your home directory", warnings[0])

    def test_app_data_goes_after_the_application_groups(self):
        groups, _warnings, _errors = restore.plan_restore(
            [{"manager": "Flatpak", "package_id": "org.example.App",
              "name": "Example"}],
            app_data=self.records,
            backup_path=str(self.backup_path),
        )
        managers = [group["manager"] for group in groups]
        self.assertEqual(managers, ["Flatpak", "AppData"])


class ScannerRegistryTests(unittest.TestCase):
    def test_user_data_directories_are_not_app_rows(self):
        sources = {source for source, _tool, _scanner in scanners._SCANNERS}
        self.assertNotIn("Flatpak user data", sources)
        self.assertNotIn("Snap user data", sources)

    def test_collect_app_data_is_not_a_scanner(self):
        # The inventory feeds the backup manifest; it is not a scan source
        # and must never appear in the application list.
        self.assertNotIn(scanners.collect_app_data, [s for _a, _b, s in
                                                    scanners._SCANNERS])


if __name__ == "__main__":
    unittest.main()
