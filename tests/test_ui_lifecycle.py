"""Executed GUI lifecycle tests (TEST-1).

The ``ui-smoke`` tests build each dialog once; these drive the window and the
cancellable progress dialog through the states a user actually reaches:
startup, refresh, a failed scan, search debounce, view switching, close, and
the cancel lifecycle of a running task.

Everything here needs ``gi`` *and* a display, so it skips on headless unit
runs and executes under ``xvfb-run`` in CI. The scan worker is replaced by a
mock: the point is the widget/coordinator state, not scanning the machine.
"""

import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.progress_dialog import TaskProgressDialog
    from appector.ui.tasks import CancelToken
    from appector.window import MainWindow

    # Widget construction needs an initialized GTK. Without a display
    # (plain headless runners) initialization fails, so skip.
    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


def _wait_until(predicate, timeout=3.0):
    """Run the default main context until ``predicate`` is true or time is up.

    GTK/Adw deliver debounce timers and dialog ``closed`` signals from the main
    loop, so a test that only calls setter methods has to pump it explicitly.
    """
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        # A blocking iteration is what actually dispatches a pending timeout;
        # iteration(False) can return without letting the timer fire.
        context.iteration(True)
    return predicate()


def _application():
    """An unregistered Adw.Application: enough to parent a real window."""
    return Adw.Application(
        application_id=f"com.appector.appector.test.t{uuid.uuid4().hex}"
    )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class MainWindowLifecycleTests(unittest.TestCase):
    """Startup, refresh, scan outcome and UI state of the real MainWindow."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = _application()
        self.run_async = Mock()
        async_patcher = patch("appector.window.run_async", self.run_async)
        async_patcher.start()
        self.addCleanup(async_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)

    def _destroy_window(self):
        pending = getattr(self.window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            self.window._search_debounce_id = None
        self.window.destroy()

    def _ui_state(self):
        path = Path(self.state_home) / "appector" / "ui.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def test_startup_starts_one_scan_and_shows_progress(self):
        self.assertEqual(self.run_async.call_count, 1)
        self.assertEqual(self.run_async.call_args.kwargs["name"], "scan")
        self.assertFalse(self.window.reload_button.get_sensitive())
        self.assertEqual(self.window.window_title.get_subtitle(), "Scanning…")

    def test_refresh_starts_exactly_one_more_scan(self):
        self.window.on_reload_clicked(self.window.reload_button)

        self.assertEqual(self.run_async.call_count, 2)
        names = [call.kwargs["name"] for call in self.run_async.call_args_list]
        self.assertEqual(names, ["scan", "scan"])
        self.assertFalse(self.window.reload_button.get_sensitive())

    def test_finished_scan_populates_the_window_and_reenables_refresh(self):
        self.window.populate_apps([], [])

        self.assertEqual(self.window.window_title.get_subtitle(), "0 apps detected")
        self.assertTrue(self.window.reload_button.get_sensitive())
        self.assertFalse(self.window.scan_spinner.get_visible())

    def test_failed_scan_stops_the_spinner_and_offers_refresh(self):
        with patch.object(self.window, "show_message") as message:
            self.window._worker_failed("scan", RuntimeError("scanner exploded"))

        self.assertFalse(self.window.scan_spinner.get_visible())
        self.assertTrue(self.window.reload_button.get_sensitive())
        message.assert_called_once()
        self.assertIn("scanner exploded", message.call_args.args[1])

    def test_search_debounce_applies_the_text_once(self):
        self.window.search_entry.set_text("vim")

        # Gtk.SearchEntry delivers "search-changed" (and the refilter is
        # debounced) from the main loop, so pump it instead of asserting now.
        self.assertTrue(_wait_until(lambda: self.window.search_text == "vim"))
        self.assertTrue(
            _wait_until(
                lambda: getattr(self.window, "_search_debounce_id", None) is None
            )
        )
        self.assertEqual(self.window.search_text, "vim")

    def test_view_switch_reaches_the_stack_and_is_remembered(self):
        self.window.grid_view_button.set_active(True)

        self.assertEqual(self.window.view_mode, "grid")
        self.assertEqual(self.window.view_stack.get_visible_child_name(), "grid")
        self.assertEqual(self._ui_state()["view_mode"], "grid")

    def test_closing_saves_the_ui_state_and_allows_the_close(self):
        self.window.grid_view_button.set_active(True)

        self.assertFalse(self.window.on_close_request())

        state = self._ui_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["view_mode"], "grid")


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class ApplicationActivationTests(unittest.TestCase):
    """The composition root builds one window and routes opened files to it."""

    def test_second_activation_reuses_the_window(self):
        from appector.app import AppectorApp

        window = Mock()
        with patch("appector.app.MainWindow", return_value=window) as factory:
            app = AppectorApp()
            app.do_activate()
            app.do_activate()

        self.assertEqual(factory.call_count, 1)
        self.assertIs(app.window, window)
        self.assertEqual(window.present.call_count, 2)

    def test_held_files_reach_the_window_exactly_once(self):
        from appector.app import AppectorApp

        app = AppectorApp()
        app.window = Mock()
        app.hold_files_to_open(["/tmp/example.deb"])

        app._flush_pending_open_paths()
        app._flush_pending_open_paths()

        app.window.open_install_files.assert_called_once_with(
            ["/tmp/example.deb"]
        )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class ProgressDialogLifecycleTests(unittest.TestCase):
    """A running task blocks closing; only a terminal state frees the dialog."""

    def setUp(self):
        self.parent = Gtk.Window()
        self.addCleanup(self.parent.destroy)
        self.token = CancelToken()

    def _dialog(self, title="Removing an app"):
        dialog = TaskProgressDialog(self.parent, title, cancel_token=self.token)
        dialog.present(self.parent)
        # force_close ignores can-close, so cleanup cannot get stuck on a
        # dialog a test deliberately left unclosable.
        def _finish_dialog():
            # Emit the signal a real close delivers (so the timers stop), then
            # tear the surface down; force_close alone cannot be observed
            # headless because no parent window is mapped.
            dialog.emit("closed")
            dialog.force_close()

        self.addCleanup(_finish_dialog)
        return dialog

    def test_a_running_task_cannot_be_closed(self):
        dialog = self._dialog()

        self.assertFalse(dialog.get_can_close())
        self.assertTrue(dialog._cancel_button.get_visible())
        self.assertFalse(dialog._close_button.get_visible())
        self.assertFalse(self.token.cancelled)

    def test_cancel_says_cancelling_and_waits_for_the_worker(self):
        dialog = self._dialog()

        dialog._on_cancel_clicked(dialog._cancel_button)

        self.assertTrue(self.token.cancelled)
        self.assertEqual(dialog._status_label.get_label(), "Cancelling…")
        self.assertFalse(dialog.get_can_close())
        self.assertFalse(dialog._cancel_button.get_sensitive())

    def test_finished_task_offers_close(self):
        dialog = self._dialog()

        dialog.finish_success("Removed.")

        self.assertTrue(dialog.get_can_close())
        self.assertTrue(dialog._close_button.get_visible())
        self.assertFalse(dialog._cancel_button.get_visible())

    def test_a_partial_stop_is_not_labelled_cancelled(self):
        dialog = self._dialog()

        dialog.finish_cancelled("Stopped after 1 of 3 items.", partial=True)

        self.assertEqual(dialog._status_label.get_label(), "Stopped (partial).")
        self.assertTrue(dialog.get_can_close())

    def test_a_full_cancel_is_labelled_cancelled(self):
        dialog = self._dialog()

        dialog.finish_cancelled("No item was started.")

        self.assertEqual(dialog._status_label.get_label(), "Cancelled.")
        self.assertTrue(dialog.get_can_close())

    def test_a_close_that_bypasses_can_close_stops_the_work(self):
        # A user close is refused while ``can-close`` is FALSE, but a dialog
        # torn down by anything else (parent destruction, force_close) must
        # not leave apt running unseen: the ``closed`` handler cancels.
        dialog = self._dialog()
        self.assertFalse(dialog.get_can_close())

        dialog.emit("closed")

        self.assertTrue(self.token.cancelled)


if __name__ == "__main__":
    unittest.main()
