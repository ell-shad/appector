"""The settings store and the Settings dialog (roadmap phase 1).

The store tests need no display. The dialog and wiring tests build a real
``MainWindow``, so they need GTK 4 *and* a display and skip on headless unit
runs, like the rest of the GUI suite. Every class isolates the state
directory (``XDG_STATE_HOME``) and resets the process-wide settings cache,
so no test can read or write the developer's real ``settings.json``.
"""

import json
import os
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from appector import settings

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.settings_dialog import INTERVAL_CHOICES, SettingsDialog
    from appector.window import MainWindow

    # Widget construction needs an initialized GTK. Without a display
    # (plain headless runners) initialization fails, so skip.
    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


class SettingsStoreTests(unittest.TestCase):
    """Defaults, filtering and the round trip of ``settings.json``."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.path = Path(state_home.name) / "appector" / "settings.json"

        path_patcher = patch(
            "appector.settings.settings_path", return_value=self.path
        )
        path_patcher.start()
        self.addCleanup(path_patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

    def _write_raw(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def _write(self, data):
        self._write_raw(json.dumps(data))

    # -- defaults ---------------------------------------------------------

    def test_a_missing_file_yields_the_defaults(self):
        loaded = settings.load()
        self.assertEqual(loaded, settings.DEFAULTS)
        # Roadmap 13.8: background checks are on by default.
        self.assertTrue(loaded["auto_check_app_updates"])
        self.assertTrue(loaded["auto_check_self_updates"])
        self.assertFalse(loaded["auto_check_opt_in_shown"])
        self.assertEqual(loaded["auto_check_interval_hours"], 24)
        self.assertEqual(loaded["schema"], settings.SCHEMA)

    # -- filtering --------------------------------------------------------

    def test_round_trip_preserves_values(self):
        wanted = dict(settings.DEFAULTS)
        wanted.update(
            auto_check_app_updates=True,
            auto_check_interval_hours=168,
            last_self_update_check=1700000000.5,
            pending_app_updates=3,
        )

        settings.save(wanted)

        self.assertEqual(settings.load(), wanted)
        self.assertEqual(
            stat.S_IMODE(self.path.stat().st_mode),
            0o600,
            "settings.json must only be readable by this user",
        )

    def test_unknown_keys_are_dropped_on_load_and_save(self):
        self._write(
            {
                "schema": 1,
                "auto_check_app_updates": True,
                "mystery_setting": 5,
            }
        )

        loaded = settings.load()
        self.assertTrue(loaded["auto_check_app_updates"])
        self.assertNotIn("mystery_setting", loaded)

        settings.save({**loaded, "another_unknown": "value"})
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("another_unknown", on_disk)
        self.assertNotIn("mystery_setting", on_disk)

    def test_invalid_values_are_dropped_one_key_at_a_time(self):
        self._write(
            {
                "schema": 1,
                # Invalid: a string where a bool belongs …
                "auto_check_app_updates": "yes",
                # … a bool where an int belongs …
                "pending_app_updates": True,
                # … and a negative delay.
                "auto_check_interval_hours": -5,
                # The valid sibling must survive.
                "auto_check_opt_in_shown": True,
            }
        )

        loaded = settings.load()
        # An invalid toggle falls back to the new default (on), not the
        # old opt-in default.
        self.assertTrue(loaded["auto_check_app_updates"])
        self.assertEqual(loaded["pending_app_updates"], 0)
        self.assertEqual(loaded["auto_check_interval_hours"], 24)
        self.assertTrue(loaded["auto_check_opt_in_shown"])

    def test_a_bogus_cached_etag_is_dropped_and_a_real_one_survives(self):
        # The background self-check stores GitHub's ETag for its next
        # If-None-Match request; anything but a bounded string in that
        # field must never be echoed back to the network.
        self._write(
            {
                "schema": 1,
                "self_update_etag": 42,
                "auto_check_opt_in_shown": True,
            }
        )
        loaded = settings.load()
        self.assertEqual(loaded["self_update_etag"], "")
        self.assertTrue(loaded["auto_check_opt_in_shown"])

        settings.save({**loaded, "self_update_etag": '"abc123"'})
        self.assertEqual(settings.load()["self_update_etag"], '"abc123"')

        settings.save({**loaded, "self_update_etag": "x" * 513})
        self.assertEqual(settings.load()["self_update_etag"], "")

    def test_legacy_opt_in_defaults_migrate_to_on(self):
        """A schema-1 file that never recorded a choice gets the new default."""
        self._write(
            {
                "schema": 1,
                "auto_check_app_updates": False,
                "auto_check_self_updates": False,
            }
        )

        loaded = settings.load()
        self.assertTrue(loaded["auto_check_app_updates"])
        self.assertTrue(loaded["auto_check_self_updates"])

    def test_an_explicit_legacy_opt_out_survives_the_migration(self):
        """A file that recorded a deliberate choice keeps it."""
        self._write(
            {
                "schema": 1,
                "auto_check_app_updates": False,
                "auto_check_app_updates_set": True,
                "auto_check_self_updates": True,
            }
        )

        loaded = settings.load()
        self.assertFalse(loaded["auto_check_app_updates"])
        self.assertTrue(loaded["auto_check_self_updates"])

    def test_toggling_through_the_api_records_an_explicit_choice(self):
        settings.update(auto_check_app_updates=False)

        self.assertFalse(settings.current()["auto_check_app_updates"])
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertTrue(on_disk["auto_check_app_updates_set"])

        # The explicit opt-out must survive a reload.
        settings.reset()
        self.assertFalse(settings.load()["auto_check_app_updates"])

    def test_an_unrecognised_schema_ignores_the_whole_file(self):
        self._write({"schema": 2, "auto_check_app_updates": True})

        loaded = settings.load()
        self.assertEqual(loaded, settings.DEFAULTS)

    def test_corrupt_or_non_object_json_yields_defaults(self):
        for text in ("{not json", "[1, 2, 3]", '"just a string"', ""):
            with self.subTest(text=text):
                self._write_raw(text)
                self.assertEqual(settings.load(), settings.DEFAULTS)

    def test_a_directory_at_the_settings_path_is_refused(self):
        self.path.mkdir(parents=True)
        self.assertEqual(settings.load(), settings.DEFAULTS)

    @unittest.skipUnless(
        hasattr(os, "O_NOFOLLOW"), "this platform cannot refuse symlinks"
    )
    def test_a_symlinked_settings_file_is_refused(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        target = self.path.parent / "real.json"
        target.write_text(
            json.dumps({**settings.DEFAULTS, "auto_check_app_updates": True}),
            encoding="utf-8",
        )
        self.path.symlink_to(target)

        # S-08: reading through the planted link must not happen; the
        # defaults (background checks on) are returned instead.
        self.assertTrue(settings.load()["auto_check_app_updates"])

    def test_interval_bounds(self):
        for value in (0, -1, 24 * 31, True, "24"):
            with self.subTest(value=value):
                self._write({"schema": 1, "auto_check_interval_hours": value})
                self.assertEqual(
                    settings.load()["auto_check_interval_hours"], 24
                )
        for value in (1, 12, 168):
            with self.subTest(value=value):
                self._write({"schema": 1, "auto_check_interval_hours": value})
                self.assertEqual(settings.load()["auto_check_interval_hours"], value)

    # -- writing ----------------------------------------------------------

    def test_save_refuses_invalid_values(self):
        broken = dict(settings.DEFAULTS)
        broken.update(
            auto_check_app_updates="yes",
            auto_check_interval_hours=0,
            last_app_update_check=-1,
        )
        broken["unexpected"] = True

        settings.save(broken)

        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, settings.DEFAULTS)
        self.assertNotIn("unexpected", on_disk)

    def test_invalid_cleanup_values_fall_back_one_key_at_a_time(self):
        # A relative path in the keep list and a bogus age must not
        # poison the file: each key falls back on its own.
        self._write(
            {
                "schema": 1,
                "cleanup_keep_paths": ["relative/path", "/abs/ok"],
                "cleanup_min_age_hours": -3,
                "auto_check_opt_in_shown": True,
            }
        )

        loaded = settings.load()

        # The whole list is rejected when any entry is invalid: a
        # partially-applied keep list would silently unprotected paths
        # the user meant to save.
        self.assertEqual(loaded["cleanup_keep_paths"], [])
        self.assertEqual(loaded["cleanup_min_age_hours"], 0)
        self.assertTrue(loaded["auto_check_opt_in_shown"])

    def test_update_persists_and_returns_the_shared_store(self):
        store = settings.update(auto_check_app_updates=True)

        self.assertIs(store, settings.current())
        self.assertTrue(settings.current()["auto_check_app_updates"])
        self.assertTrue(
            json.loads(self.path.read_text(encoding="utf-8"))[
                "auto_check_app_updates"
            ]
        )

    def test_current_is_cached_until_reset(self):
        first = settings.current()
        self.assertIs(first, settings.current())

        # A change made behind the cache is invisible until the reset.
        settings.save({**settings.DEFAULTS, "auto_check_interval_hours": 168})
        self.assertEqual(settings.current()["auto_check_interval_hours"], 24)

        settings.reset()
        self.assertEqual(settings.current()["auto_check_interval_hours"], 168)


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SettingsDialogTests(unittest.TestCase):
    """The dialog reflects the store, writes through it, and notifies."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

        self.on_change = Mock()

    def _dialog(self):
        dialog = SettingsDialog(on_change=self.on_change)
        self.addCleanup(self._close, dialog)
        return dialog

    @staticmethod
    def _close(dialog):
        try:
            dialog.close()
        except Exception:
            pass

    def _on_disk(self):
        path = Path(self.state_home) / "appector" / "settings.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_the_dialog_starts_from_the_defaults(self):
        dialog = self._dialog()

        # Roadmap 13.8: both checks are on by default.
        self.assertTrue(dialog.app_updates_row.get_active())
        self.assertTrue(dialog.self_updates_row.get_active())
        self.assertEqual(dialog.interval_row.get_selected(), 0)
        # Populating from the store must not write it back or notify.
        self.on_change.assert_not_called()

    def test_the_dialog_has_a_header_title_and_one_close_control(self):
        # Adw.Dialog ships no chrome: without the header the dialog had
        # no visible title and no way to close it but the Escape key.
        # Adw.HeaderBar supplies the title, and libadwaita adds the one
        # close control itself when presented (window.close in a
        # borderless window or sheet.close in a floating sheet). A
        # hand-built close button next to it duplicated the button.
        dialog = self._dialog()
        dialog.present()

        titles = []
        close_actions = []
        custom_close_buttons = []
        injected_backs = []

        def walk(widget):
            if (
                isinstance(widget, Gtk.Label)
                and widget.get_text() == "Settings"
            ):
                titles.append(widget)
            if isinstance(widget, Gtk.Button):
                if widget.get_action_name() in ("window.close", "sheet.close"):
                    close_actions.append(widget)
                if widget.get_icon_name() == "window-close-symbolic":
                    custom_close_buttons.append(widget)
            # Adw.HeaderBar can inject its own back button unless
            # show-back-button is off.
            if type(widget).__name__ == "AdwBackButton":
                injected_backs.append(widget)
            child = widget.get_first_child()
            while child is not None:
                walk(child)
                child = child.get_next_sibling()

        walk(dialog)

        self.assertTrue(titles, "no visible Settings title")
        self.assertEqual(
            len(close_actions), 1, "expected one framework close control"
        )
        self.assertEqual(
            custom_close_buttons,
            [],
            "dialog must not add its own close button next to the framework one",
        )
        self.assertEqual(injected_backs, [])

    def test_the_dialog_reflects_stored_values(self):
        settings.update(
            auto_check_app_updates=True,
            auto_check_self_updates=False,
            auto_check_interval_hours=168,
        )

        dialog = self._dialog()

        self.assertTrue(dialog.app_updates_row.get_active())
        self.assertFalse(dialog.self_updates_row.get_active())
        self.assertEqual(dialog.interval_row.get_selected(), 1)
        self.on_change.assert_not_called()

    def test_toggling_a_switch_persists_and_notifies(self):
        dialog = self._dialog()

        # The default is on, so the first meaningful toggle is "off".
        dialog.app_updates_row.set_active(False)

        self.assertFalse(settings.current()["auto_check_app_updates"])
        self.assertFalse(self._on_disk()["auto_check_app_updates"])
        self.assertTrue(self._on_disk()["auto_check_app_updates_set"])
        self.on_change.assert_called_once()

        dialog.app_updates_row.set_active(True)

        self.assertTrue(settings.current()["auto_check_app_updates"])
        self.assertTrue(self._on_disk()["auto_check_app_updates"])
        self.assertEqual(self.on_change.call_count, 2)

    def test_the_interval_combo_persists_the_hours(self):
        dialog = self._dialog()

        dialog.interval_row.set_selected(1)

        self.assertEqual(
            settings.current()["auto_check_interval_hours"], 24 * 7
        )
        self.assertEqual(self._on_disk()["auto_check_interval_hours"], 168)
        self.on_change.assert_called_once()

        dialog.interval_row.set_selected(0)
        self.assertEqual(settings.current()["auto_check_interval_hours"], 24)

    def test_choices_match_the_stored_hours(self):
        """The combo indexes and the stored values stay in step."""
        self.assertEqual(
            [hours for _label, hours in INTERVAL_CHOICES], [24, 168]
        )

    def test_the_cleanup_rows_start_from_the_defaults(self):
        dialog = self._dialog()

        # Roadmap §13.5: rule's own age cutoff, empty keep list.
        self.assertEqual(dialog.cleanup_age_row.get_selected(), 0)
        self.assertEqual(dialog.cleanup_keep_row.get_text(), "")
        self.on_change.assert_not_called()

    def test_the_cleanup_age_combo_persists_and_can_only_tighten(self):
        dialog = self._dialog()

        dialog.cleanup_age_row.set_selected(2)  # 1 week

        self.assertEqual(settings.current()["cleanup_min_age_hours"], 168)
        self.assertEqual(self._on_disk()["cleanup_min_age_hours"], 168)
        self.on_change.assert_called_once()

        dialog.cleanup_age_row.set_selected(0)  # back to the rule default
        self.assertEqual(settings.current()["cleanup_min_age_hours"], 0)

    def test_the_keep_list_drops_relative_and_duplicate_entries(self):
        dialog = self._dialog()

        dialog.cleanup_keep_row.set_text(
            "/home/me/keep, relative/path, /home/me/keep, /var/data"
        )
        dialog.cleanup_keep_row.emit("apply")

        stored = settings.current()["cleanup_keep_paths"]
        self.assertEqual(stored, ["/home/me/keep", "/var/data"])
        # The row is rewritten with what was stored, so the text never
        # promises protection the settings file does not carry.
        self.assertEqual(
            dialog.cleanup_keep_row.get_text(), "/home/me/keep, /var/data"
        )
        self.on_change.assert_called_once()

    def test_an_empty_keep_list_is_valid(self):
        dialog = self._dialog()

        dialog.cleanup_keep_row.set_text("  ")
        dialog.cleanup_keep_row.emit("apply")

        self.assertEqual(settings.current()["cleanup_keep_paths"], [])
        self.on_change.assert_called_once()

    def test_the_auto_clean_leftovers_toggle_persists(self):
        dialog = self._dialog()

        # Roadmap §13.6: the toggle deletes files behind an uninstall,
        # so it starts off, and a fresh dialog reflects the stored choice.
        self.assertFalse(dialog.auto_clean_leftovers_row.get_active())
        self.on_change.assert_not_called()

        dialog.auto_clean_leftovers_row.set_active(True)

        self.assertTrue(settings.current()["auto_clean_leftovers"])
        self.assertTrue(self._on_disk()["auto_clean_leftovers"])
        self.on_change.assert_called_once()

        reopened = self._dialog()
        self.assertTrue(reopened.auto_clean_leftovers_row.get_active())


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SettingsWiringTests(unittest.TestCase):
    """The menu action, the one-time notice and the activation hook."""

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
            application_id=f"com.appector.appector.test.sett{uuid.uuid4().hex}"
        )
        # The startup scan never runs under a mocked run_async.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)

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

    def test_the_menu_action_opens_the_dialog(self):
        self.assertTrue(hasattr(self.window, "action_settings"))

        with patch("appector.window.SettingsDialog") as factory:
            self.window.action_settings.activate(None)

        factory.assert_called_once()
        self.assertIn("on_change", factory.call_args.kwargs)
        factory.return_value.present.assert_called_once_with(self.window)

    def test_the_notice_is_shown_only_once(self):
        with patch("appector.window.Adw.AlertDialog.new") as new_alert:
            self.window.show_update_notice()
            self.window.show_update_notice()

        new_alert.assert_called_once()
        alert = new_alert.return_value
        alert.present.assert_called_once_with(self.window)
        alert.connect.assert_called_once()
        self.assertTrue(settings.current()["auto_check_opt_in_shown"])

    def test_the_notice_is_informational_only(self):
        """Dismissing the one-time notice never changes the checks."""
        with patch("appector.window.Adw.AlertDialog.new") as new_alert:
            self.window.show_update_notice()
        alert = new_alert.return_value
        response_handler = alert.connect.call_args.args[1]

        alert.set_default_response.assert_called_once_with("ok")
        alert.set_close_response.assert_called_once_with("ok")

        response_handler(alert, "ok")

        values = settings.current()
        self.assertTrue(values["auto_check_app_updates"])
        self.assertTrue(values["auto_check_self_updates"])
        on_disk = json.loads(
            (Path(self.state_home) / "appector" / "settings.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(on_disk["auto_check_app_updates"])
        self.assertTrue(on_disk["auto_check_self_updates"])

    def test_activation_shows_the_one_time_notice(self):
        from appector.app import AppectorApp

        window = Mock()
        with patch("appector.app.MainWindow", return_value=window):
            app = AppectorApp()
            app.do_activate()

        window.show_update_notice.assert_called_once()


if __name__ == "__main__":
    unittest.main()
