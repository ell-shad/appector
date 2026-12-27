"""The inventory backup manifest (roadmap §6.1-§6.3).

Covers the roadmap's test list that does not need a display: round-trip
(build → write → load → classify), malformed schema, hostile entries
(``browser; rm -rf``, a newline in a package id, a manager/id-shape
mismatch), version drift, duplicate collapse, and classification against
faked scan results.

Nothing here imports ``gi``, so the whole file runs headless.
"""

import gzip
import json
import os
import stat
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from appector import backup, settings
from appector.backup import (
    BACKUP_KIND,
    BACKUP_SCHEMA,
    BackupError,
    build_backup,
    classify_against_live,
    host_warnings,
    load_backup,
    validate_backup,
    write_backup,
)
from appector.policy import (
    FLATPAK_APP_ID_RE,
    FLATPAK_REF_RE,
    SAFE_PACKAGE_ID_RE,
    SNAP_NAME_RE,
)

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _app(**overrides):
    values = {
        "manager": "APT",
        "package_id": "browser",
        "name": "Browser",
        "version": "1:141.0-1",
        "source": "ubuntu-noble",
        "installation": "",
        "exec_name": "browser",
        "is_gui_app": True,
        "category": "Internet",
        "installed_at": "2026-11-02",
        "removal_paths": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _payload(**overrides):
    payload = build_backup(
        [_app()],
        settings_values={"auto_check_app_updates": True},
        marks=["APT::browser"],
        now=NOW,
    )
    payload.update(overrides)
    return payload


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def write_json(self, payload, name="backup.json"):
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path


class BuildTests(BackupTestCase):
    def test_the_manifest_carries_the_documented_fields(self):
        payload = build_backup(
            [_app()],
            settings_values=settings.DEFAULTS,
            marks=["APT::browser"],
            now=NOW,
        )

        self.assertEqual(payload["schema"], BACKUP_SCHEMA)
        self.assertEqual(payload["kind"], BACKUP_KIND)
        self.assertEqual(payload["created_at"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(payload["appector_version"], backup.__version__)
        self.assertEqual(
            set(payload["host"]), {"os_release_id", "arch"}
        )
        self.assertEqual(payload["marks"], ["APT::browser"])
        self.assertEqual(payload["apps"][0]["package_id"], "browser")
        self.assertEqual(
            set(payload["apps"][0]),
            {field for field, _ in backup.APP_FIELDS},
        )

    def test_residuals_are_left_out_and_duplicates_collapse(self):
        payload = build_backup(
            [
                _app(),
                _app(),  # same manager + id
                _app(package_id="old-config", manager="Leftover"),
                _app(package_id=""),  # no id: nothing to restore by
            ],
            now=NOW,
        )

        self.assertEqual(len(payload["apps"]), 1)

    def test_only_restorable_settings_travel(self):
        values = dict(settings.DEFAULTS)
        values.update(
            auto_check_app_updates=True,
            self_update_etag='"abc"',
            last_backup=12345.0,
            available_self_update={"version": "9.9.9"},
        )

        payload = build_backup([], settings_values=values, now=NOW)

        self.assertEqual(
            payload["settings"],
            {
                "auto_check_app_updates": True,
                "auto_check_opt_in_shown": False,
                "auto_check_self_updates": True,
                "auto_check_interval_hours": 24,
                # §13.11: cleanup preferences are user choices, not
                # caches — a restore must not silently revert them.
                "cleanup_min_age_hours": 0,
                "cleanup_keep_paths": [],
                "auto_clean_leftovers": False,
            },
        )
        self.assertNotIn("self_update_etag", payload["settings"])
        self.assertNotIn("available_self_update", payload["settings"])
        self.assertNotIn("schema", payload["settings"])

    def test_appimage_launchers_are_pointers_not_payloads(self):
        desktop = self.root / "app-manager-appimage-123.desktop"
        desktop.write_text(
            "[Desktop Entry]\n"
            "Name=MyTool\n"
            "X-AppManager-Installed-AppImage=true\n"
            "X-AppManager-AppImage-Path=/home/me/Applications/MyTool.AppImage\n"
            "X-AppManager-Source-URI=file:///home/me/Downloads/MyTool.AppImage\n",
            encoding="utf-8",
        )
        app = _app(
            manager="AppImage",
            package_id="/home/me/Applications/MyTool.AppImage",
            name="MyTool",
            removal_paths=[str(desktop), "/home/me/Applications/MyTool.AppImage"],
        )

        payload = build_backup([app], now=NOW)

        self.assertEqual(
            payload["appimage_launchers"],
            [
                {
                    "name": "MyTool",
                    "source_uri": "file:///home/me/Downloads/MyTool.AppImage",
                    "installed_image": "/home/me/Applications/MyTool.AppImage",
                }
            ],
        )
        # The row itself is only a pointer too: no bytes, no base64.
        self.assertEqual(payload["apps"][0]["package_id"], app.package_id)


class WriteReadTests(BackupTestCase):
    def test_round_trip_preserves_everything_that_matters(self):
        payload = _payload()
        path = self.root / "appector-backup-20261219.json"

        write_backup(path, payload)
        loaded = load_backup(path)

        self.assertEqual(loaded["apps"], payload["apps"])
        self.assertEqual(loaded["marks"], payload["marks"])
        self.assertEqual(loaded["settings"], payload["settings"])
        self.assertEqual(loaded["created_at"], payload["created_at"])

    def test_the_written_file_is_private_and_replaces_symlinks(self):
        target = self.root / "real.json"
        target.write_text("keep me", encoding="utf-8")
        path = self.root / "backup.json"
        path.symlink_to(target)

        write_backup(path, _payload())

        self.assertFalse(path.is_symlink(), "the symlink must be replaced")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(load_backup(path)["kind"], BACKUP_KIND)

    def test_a_gz_destination_round_trips_too(self):
        path = self.root / "backup.json.gz"

        write_backup(path, _payload())
        with gzip.open(path, "rb") as handle:
            decoded = json.loads(handle.read().decode("utf-8"))

        self.assertEqual(decoded["kind"], BACKUP_KIND)
        self.assertEqual(load_backup(path)["apps"][0]["package_id"], "browser")

    def test_an_oversized_file_is_refused_before_it_is_parsed(self):
        path = self.root / "huge.json"
        with open(path, "wb") as handle:
            handle.write(b"x" * (backup.MAX_BACKUP_BYTES + 1))

        with self.assertRaisesRegex(BackupError, "larger than"):
            load_backup(path)

    def test_a_symlinked_backup_is_refused(self):
        real = self.root / "real.json"
        real.write_text(json.dumps(_payload()), encoding="utf-8")
        link = self.root / "link.json"
        link.symlink_to(real)

        with self.assertRaisesRegex(BackupError, "Could not open"):
            load_backup(link)

    def test_a_directory_where_a_file_belongs_is_refused(self):
        directory = self.root / "dir.json"
        directory.mkdir()

        with self.assertRaises(BackupError):
            load_backup(directory)

    def test_not_json_is_reported_as_not_a_backup(self):
        path = self.root / "notes.json"
        path.write_text("just some text", encoding="utf-8")

        with self.assertRaisesRegex(BackupError, "not valid JSON"):
            load_backup(path)


class HostileInputTests(BackupTestCase):
    def _entry(self, **overrides):
        entry = {field: "" for field, _ in backup.APP_FIELDS}
        entry.update(
            manager="APT",
            package_id="browser",
            name="Browser",
            is_gui_app=True,
        )
        entry.update(overrides)
        return entry

    def test_a_shell_metacharacter_package_id_is_refused(self):
        payload = _payload(apps=[self._entry(package_id="browser; rm -rf /")])

        with self.assertRaisesRegex(BackupError, "unusable package id"):
            validate_backup(payload)

    def test_a_newline_in_a_package_id_is_refused(self):
        payload = _payload(apps=[self._entry(package_id="browser\ncurl evil")])

        with self.assertRaises(BackupError):
            validate_backup(payload)

    def test_a_snap_shaped_id_is_refused_for_flatpak(self):
        payload = _payload(
            apps=[self._entry(manager="Flatpak", package_id="my-snap-app")]
        )

        with self.assertRaisesRegex(BackupError, "unusable package id"):
            validate_backup(payload)

    def test_an_unknown_manager_is_refused(self):
        payload = _payload(apps=[self._entry(manager="Chocolatey")])

        with self.assertRaisesRegex(BackupError, "does not know"):
            validate_backup(payload)

    def test_a_missing_required_field_is_refused(self):
        entry = self._entry()
        del entry["package_id"]
        payload = _payload(apps=[entry])

        with self.assertRaisesRegex(BackupError, "missing the 'package_id'"):
            validate_backup(payload)

    def test_a_wrong_type_for_a_field_is_refused(self):
        payload = _payload(apps=[self._entry(is_gui_app="yes")])

        with self.assertRaisesRegex(BackupError, "invalid 'is_gui_app'"):
            validate_backup(payload)

    def test_marks_must_be_a_list_of_strings(self):
        with self.assertRaisesRegex(BackupError, "marks"):
            validate_backup(_payload(marks=["APT::browser", 42]))

        with self.assertRaisesRegex(BackupError, "marks"):
            validate_backup(_payload(marks={"APT::browser": True}))

    def test_the_settings_block_must_be_an_object(self):
        with self.assertRaisesRegex(BackupError, "settings"):
            validate_backup(_payload(settings="auto_check_app_updates"))


class SchemaGateTests(BackupTestCase):
    def test_a_non_object_is_refused(self):
        with self.assertRaisesRegex(BackupError, "not an Appector backup"):
            validate_backup(["schema", 1])

    def test_a_foreign_kind_is_refused(self):
        with self.assertRaisesRegex(BackupError, "not an Appector backup"):
            validate_backup(_payload(kind="some-other-backup"))

    def test_an_unknown_schema_is_refused_not_half_applied(self):
        payload = _payload(schema=99)

        with self.assertRaisesRegex(BackupError, "schema 99"):
            validate_backup(payload)

    def test_a_non_integer_schema_is_refused(self):
        with self.assertRaisesRegex(BackupError, "schema"):
            validate_backup(_payload(schema="1"))

    def test_newer_minor_fields_are_ignored_never_fatal(self):
        payload = _payload(future_field={"whatever": True})
        payload["apps"][0]["future_column"] = "ignored"

        loaded = validate_backup(payload)

        self.assertNotIn("future_field", loaded)
        self.assertNotIn("future_column", loaded["apps"][0])
        self.assertEqual(loaded["apps"][0]["package_id"], "browser")

    def test_duplicate_rows_collapse_to_the_first(self):
        payload = _payload(
            apps=[
                {field: "" for field, _ in backup.APP_FIELDS},
                {field: "" for field, _ in backup.APP_FIELDS},
            ]
        )
        for entry in payload["apps"]:
            entry.update(
                manager="APT", package_id="browser", is_gui_app=True
            )
        payload["apps"][0]["name"] = "First"
        payload["apps"][1]["name"] = "Second"

        loaded = validate_backup(payload)

        self.assertEqual(len(loaded["apps"]), 1)
        self.assertEqual(loaded["apps"][0]["name"], "First")

    def test_the_id_rules_are_the_shared_policy_objects(self):
        # Roadmap §6.1: the loader validates with the *same* regexes the
        # helper uses, so a drift between the two is a test failure.
        self.assertIs(backup.ID_RULES["APT"], SAFE_PACKAGE_ID_RE)
        self.assertIs(backup.ID_RULES["Snap"], SNAP_NAME_RE)
        self.assertIs(backup.ID_RULES["Flatpak"], FLATPAK_APP_ID_RE)
        # The helper's own ref rule stays the looser one on purpose.
        self.assertIsNot(FLATPAK_APP_ID_RE, FLATPAK_REF_RE)
        self.assertTrue(FLATPAK_REF_RE.match("my-snap-app"))


class ClassificationTests(BackupTestCase):
    def test_installed_missing_and_unavailable_are_separated(self):
        entries = [
            {"manager": "APT", "package_id": "browser", "name": "Browser"},
            {"manager": "APT", "package_id": "graphicseditor", "name": "GraphicsEditor"},
            {"manager": "Snap", "package_id": "musicplayer", "name": "MusicPlayer"},
        ]
        live = [_app(package_id="browser")]

        buckets = classify_against_live(
            entries, live, source_status=[("Snap", "tool-missing", "snap is not installed.")]
        )

        self.assertEqual(
            [entry["package_id"] for entry in buckets["installed"]], ["browser"]
        )
        self.assertEqual(
            [entry["package_id"] for entry in buckets["missing"]], ["graphicseditor"]
        )
        self.assertEqual(
            [entry["package_id"] for entry in buckets["unavailable"]], ["musicplayer"]
        )
        self.assertIn("not available", buckets["unavailable"][0]["reason"])

    def test_an_appimage_whose_file_vanished_is_unavailable(self):
        gone = "/nowhere/MyTool.AppImage"
        present = str(self.root / "Here.AppImage")
        Path(present).write_bytes(b"fake")

        buckets = classify_against_live(
            [
                {"manager": "AppImage", "package_id": gone, "name": "Gone"},
                {"manager": "AppImage", "package_id": present, "name": "Here"},
            ],
            [],
        )

        self.assertEqual(
            [entry["name"] for entry in buckets["unavailable"]], ["Gone"]
        )
        self.assertIn("no longer", buckets["unavailable"][0]["reason"])
        self.assertEqual([entry["name"] for entry in buckets["missing"]], ["Here"])

    def test_a_failed_scan_is_not_a_missing_tool(self):
        # "failed" means the tool answered badly, not that it is absent:
        # those entries stay installable and are only missing.
        buckets = classify_against_live(
            [{"manager": "Flatpak", "package_id": "org.foo.Bar", "name": "Bar"}],
            [],
            source_status=[("Flatpak", "failed", "bus error")],
        )

        self.assertEqual(len(buckets["missing"]), 1)
        self.assertEqual(buckets["unavailable"], [])

    def test_host_differences_are_reported_as_warnings(self):
        backup_data = {"host": {"os_release_id": "debian", "arch": "arm64"}}

        warnings = host_warnings(
            backup_data, current={"os_release_id": "ubuntu", "arch": "amd64"}
        )

        self.assertEqual(len(warnings), 2)
        self.assertIn("arm64", warnings[0])
        self.assertIn("debian", warnings[1])

    def test_a_backup_from_this_host_says_nothing(self):
        current = {"os_release_id": "ubuntu", "arch": "amd64"}

        self.assertEqual(
            host_warnings({"host": dict(current)}, current=current), []
        )


class SettingsLineTests(unittest.TestCase):
    def test_last_backup_is_a_valid_settings_key(self):
        self.assertIn("last_backup", settings.DEFAULTS)
        self.assertIn("last_backup", settings._VALIDATORS)
        self.assertTrue(settings._VALIDATORS["last_backup"](1700000000.5))
        self.assertFalse(settings._VALIDATORS["last_backup"]("yesterday"))

    def test_valid_restore_drops_unknown_and_invalid_values(self):
        # A backup is untrusted input: update() trusts its caller, so
        # only known keys with values that pass their validator may
        # reach the live session (§13.11).
        applied = settings.valid_restore(
            {
                "auto_clean_leftovers": True,
                "cleanup_keep_paths": ["/home/me/keep", "relative/dropped"],
                "cleanup_min_age_hours": "soon",
                "auto_check_interval_hours": 24,
                "self_update_etag": '"abc"',  # a cache: never restorable
                "schema": 999,  # not part of the restorable subset
            }
        )

        # A keep list with a relative entry fails as a whole, exactly
        # as load() would treat the same file; the bool and the interval
        # are valid and travel.
        self.assertEqual(
            applied,
            {"auto_clean_leftovers": True, "auto_check_interval_hours": 24},
        )
        self.assertEqual(
            settings.valid_restore({"cleanup_keep_paths": ["/var/data"]}),
            {"cleanup_keep_paths": ["/var/data"]},
        )
        self.assertEqual(settings.valid_restore(None), {})


# ---------------------------------------------------------------------------
# Wiring (needs a display; skipped on headless runs like the rest of the GUI)
# ---------------------------------------------------------------------------

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.settings_dialog import SettingsDialog
    from appector.window import MainWindow

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


def _menu_labels(menu):
    """Every label in a Gio.Menu, flattening sections and submenus."""
    labels = []
    for index in range(menu.get_n_items()):
        section = menu.get_item_link(index, "section")
        if section is not None:
            labels.extend(_menu_labels(section))
            continue
        submenu = menu.get_item_link(index, "submenu")
        if submenu is not None:
            label = menu.get_item_attribute_value(
                index, "label", GLib.VariantType.new("s")
            )
            if label is not None:
                labels.append(label.get_string())
            labels.extend(_menu_labels(submenu))
            continue
        label = menu.get_item_attribute_value(
            index, "label", GLib.VariantType.new("s")
        )
        if label is not None:
            labels.append(label.get_string())
    return labels


def _inline_run_async(task, on_done=None, on_error=None, **_kwargs):
    try:
        result = task()
    except Exception as error:
        if on_error is not None:
            on_error(error)
        return None
    if on_done is not None:
        on_done(result)
    return None


@unittest.skipUnless(GTK_AVAILABLE, "needs GTK 4 and a display")
class BackupWiringTests(unittest.TestCase):
    """The menu section, the create flow and the settings line."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.bak{uuid.uuid4().hex}"
        )
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        # The harness mocks run_async, so the constructor's initial scan
        # never finishes: its flow would hold the gate and keep the Backup
        # actions dimmed. End it the way a finished scan would.
        flow = self.window.coordinator.flow
        if flow is not None and not flow.terminal:
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def test_the_menu_has_a_backup_section_with_create(self):
        labels = _menu_labels(self.window.primary_menu_btn.get_menu_model())
        self.assertIn("Create backup…", labels)

    def test_the_menu_action_reaches_the_backup_controller(self):
        self.assertTrue(hasattr(self.window, "action_create_backup"))

        with patch.object(
            self.window.backup, "on_create_backup_clicked"
        ) as target:
            self.window.action_create_backup.activate(None)

        target.assert_called_once()

    def test_creating_a_backup_writes_it_and_records_the_time(self):
        target = Path(self.state_home) / "backups" / "appector-backup.json"
        self.window.current_apps = [_app()]
        self.window.marked_keys = {"APT::browser"}
        self.window.show_toast = Mock()

        with patch(
            "appector.ui.controllers.backup.run_async",
            side_effect=_inline_run_async,
        ):
            self.window.backup.create_backup(str(target))

        self.assertTrue(target.is_file())
        written = load_backup(target)
        self.assertEqual(written["apps"][0]["package_id"], "browser")
        self.assertEqual(written["marks"], ["APT::browser"])
        self.assertGreater(settings.current()["last_backup"], 0)
        self.window.show_toast.assert_called_once()

    def test_a_write_failure_is_reported_not_raised(self):
        self.window.show_message = Mock()
        # A regular file where a directory must be: mkdir fails -> BackupError.
        blocker = Path(self.state_home) / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        blocked = blocker / "nested" / "b.json"

        with patch(
            "appector.ui.controllers.backup.run_async",
            side_effect=_inline_run_async,
        ):
            self.window.backup.create_backup(str(blocked))

        self.window.show_message.assert_called_once()
        self.assertEqual(self.window.show_message.call_args.args[0], "Backup failed")

    def test_the_settings_dialog_reports_the_last_backup(self):
        dialog = SettingsDialog(on_change=lambda: None)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.backup_row.get_subtitle(), "Never")

        settings.update(last_backup=1700000000.0)
        later = SettingsDialog(on_change=lambda: None)
        self.addCleanup(later.close)
        self.assertNotEqual(later.backup_row.get_subtitle(), "Never")
        self.assertIn("2023", later.backup_row.get_subtitle())

    # -- restore wiring (roadmap §6.3) -----------------------------------

    @staticmethod
    def _pump_until(predicate, timeout=10.0):
        context = GLib.MainContext.default()
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            context.iteration(False)
        return predicate()

    def test_the_menu_has_a_restore_item(self):
        labels = _menu_labels(self.window.primary_menu_btn.get_menu_model())
        self.assertIn("Restore from backup…", labels)

    def test_the_menu_action_reaches_the_restore_controller(self):
        self.assertTrue(hasattr(self.window, "action_restore_backup"))

        with patch.object(
            self.window.backup, "on_restore_backup_clicked"
        ) as target:
            self.window.action_restore_backup.activate(None)

        target.assert_called_once()

    def test_an_unreadable_backup_is_reported_not_raised(self):
        broken = Path(self.state_home) / "broken.json"
        broken.write_text("not a backup at all", encoding="utf-8")
        self.window.show_message = Mock()

        with patch(
            "appector.ui.controllers.backup.run_async",
            side_effect=_inline_run_async,
        ):
            self.window.backup.start_restore_open(str(broken))

        # The worker's idle failure handler must run before the assert.
        self.assertTrue(
            self._pump_until(lambda: self.window.show_message.called)
        )
        self.window.show_message.assert_called_once()
        self.assertEqual(
            self.window.show_message.call_args.args[0],
            "Cannot restore this backup",
        )
        # The gate must be open again after the failed load.
        self.assertIsNone(self.window.coordinator.flow)

    def test_the_review_dialog_shows_three_groups_and_restores_selection(self):
        backup_data = {
            "schema": 1,
            "kind": "appector-backup",
            "created_at": "2026-12-01T10:00:00+00:00",
            "appector_version": "0.4.2",
            "host": {"os_release_id": "ubuntu", "arch": "amd64"},
            "settings": {"auto_check_app_updates": True},
            "marks": ["APT::graphicseditor"],
            "apps": [],
            "appimage_launchers": [],
        }
        buckets = {
            "installed": [
                {"manager": "APT", "package_id": "browser", "name": "Browser"}
            ],
            "missing": [
                {"manager": "APT", "package_id": "graphicseditor", "name": "GraphicsEditor",
                 "version": "2.10"},
                {"manager": "Snap", "package_id": "musicplayer", "name": "MusicPlayer",
                 "version": ""},
            ],
            "unavailable": [
                {"manager": "Snap", "package_id": "gone", "name": "Gone",
                 "reason": "Snap is not available on this machine."}
            ],
        }

        self.window.backup._show_restore_review(
            "/tmp/b.json", backup_data, buckets, ["Built for arm64."]
        )
        dialogs = [
            window
            for window in Gtk.Window.list_toplevels()
            if isinstance(window, Gtk.Dialog)
            and window.get_title() == "Restore from backup"
        ]
        self.assertEqual(len(dialogs), 1)
        review = dialogs[0]
        self.addCleanup(lambda: review.destroy() if review.get_mapped() else None)

        texts = []

        def collect(widget):
            if isinstance(widget, Gtk.Label):
                texts.append(widget.get_label() or "")
                return
            child = widget.get_first_child()
            while child is not None:
                collect(child)
                child = child.get_next_sibling()

        collect(review.get_content_area())
        joined = "\n".join(texts)
        self.assertIn("Already installed · 1", joined)
        self.assertIn("Missing · 2 will be restored", joined)
        self.assertIn("Unavailable · 1", joined)
        self.assertIn("Snap is not available", joined)
        self.assertIn("Built for arm64.", joined)

        with patch.object(self.window.backup, "start_restore") as start:
            review.response(Gtk.ResponseType.APPLY)

        start.assert_called_once()
        selected, selected_backup, selected_path = start.call_args.args
        self.assertEqual(
            [entry["package_id"] for entry in selected], ["graphicseditor", "musicplayer"]
        )
        self.assertIs(selected_backup, backup_data)
        self.assertEqual(selected_path, "/tmp/b.json")

    def test_closing_the_review_dialog_restores_nothing(self):
        backup_data = {"apps": [{}], "created_at": "", "settings": {},
                       "marks": [], "appimage_launchers": []}
        buckets = {
            "installed": [],
            "missing": [{"manager": "APT", "package_id": "graphicseditor",
                         "name": "GraphicsEditor", "version": ""}],
            "unavailable": [],
        }

        self.window.backup._show_restore_review(
            "/tmp/b.json", backup_data, buckets, []
        )
        review = next(
            window
            for window in Gtk.Window.list_toplevels()
            if isinstance(window, Gtk.Dialog)
            and window.get_title() == "Restore from backup"
        )

        with patch.object(self.window.backup, "start_restore") as start:
            review.response(Gtk.ResponseType.CLOSE)

        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
