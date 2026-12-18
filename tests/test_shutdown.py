"""Shutdown coordination tests (P2, R4 §3.4).

Window close, WM/session close, app quit and forced destruction while an
operation runs: the coordinator must intercept, cancel through the real
``CancelToken``, wait for the flow's terminal report and only then quit.
An idle window and a scan that already finished must stay closable.

Everything here needs ``gi`` *and* a display, so it skips on headless
unit runs and executes under ``xvfb-run`` in CI — same rule as the other
lifecycle tests. The scan worker is replaced by a mock: the point is the
close/quit decision, not scanning the machine.

A "backup" operation does not exist yet (Phase 4); it enters the gate as
another coordinator flow and is covered by the generic cases below.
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

    from appector.app import AppectorApp
    from appector.flow import FlowState
    from appector.ui.progress_dialog import TaskProgressDialog
    from appector.ui.tasks import CancelToken
    from appector.window import MainWindow

    # Widget construction needs an initialized GTK. Without a display
    # (plain headless runners) initialization fails, so skip.
    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


def _wait_until(predicate, timeout=3.0):
    """Run the default main context until ``predicate`` is true or time is up."""
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        context.iteration(True)
    return predicate()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class ShutdownCoordinatorTests(unittest.TestCase):
    """Close/quit is intercepted while a flow runs and proceeds when idle."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.s{uuid.uuid4().hex}"
        )
        # The startup scan never runs under a mocked run_async; finish it
        # so the CONCUR-1 gate is free for the operation under test.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        shutdown = getattr(window, "shutdown", None)
        if shutdown is not None:
            shutdown.cancel_pending()
        dialog = getattr(window.coordinator, "dialog", None)
        force_close = getattr(dialog, "force_close", None)
        if callable(force_close):
            try:
                force_close()
            except Exception:
                pass
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def _ui_state(self):
        path = Path(self.state_home) / "appector" / "ui.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _choice(self):
        shutdown = self.window.shutdown
        self.assertIsNotNone(
            shutdown._choice, "no shutdown choice was presented"
        )
        return shutdown._choice

    def _begin(self, kind="removal"):
        flow = self.window.begin_flow(kind)
        self.assertIsNotNone(flow)
        return flow

    def _finish_release(self, flow):
        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)

    # -- idle paths -------------------------------------------------------

    def test_idle_close_saves_state_and_allows_the_close(self):
        self.assertFalse(self.window.on_close_request())
        self.assertIsNotNone(self._ui_state())
        self.assertIsNone(self.window.shutdown._choice)

    def test_idle_quit_saves_state_and_quits(self):
        app = AppectorApp()
        app.window = self.window

        with patch.object(app, "quit") as quit_mock:
            app._on_quit()

        quit_mock.assert_called_once()
        self.assertIsNotNone(self._ui_state())

    def test_a_finished_flow_no_longer_blocks_shutdown(self):
        """A terminal flow still holding the gate must not trap the window.

        The stale choice the ended operation leaves on screen is discarded
        instead of blocking every later close.
        """
        flow = self._begin()
        self.assertTrue(self.window.on_close_request())
        self.assertIsNotNone(self.window.shutdown._choice)

        # The worker finishes while the choice is still up.
        self._finish_release(flow)
        self.assertFalse(self.window.shutdown.busy)

        self.assertFalse(self.window.on_close_request())
        self.assertIsNone(self.window.shutdown._choice)

    # -- window close -----------------------------------------------------

    def test_close_is_intercepted_for_every_operation_kind(self):
        for kind in ("removal", "update installation", "installation", "scan"):
            with self.subTest(kind=kind):
                flow = self._begin(kind)

                self.assertTrue(self.window.on_close_request())
                choice = self._choice()
                self.assertEqual(choice.get_heading(), "Operation in progress")
                self.assertIn(kind, choice.get_body())
                # "Keep Open" is the safe default; exit is the destructive one.
                self.assertEqual(choice.get_default_response(), "keep")

                choice.emit("response", "keep")
                self.assertIsNone(self.window.shutdown._choice)
                self.assertFalse(self.window.shutdown.exiting)
                self.assertFalse(flow.terminal)

                self._finish_release(flow)

        self.assertFalse(self.window.on_close_request())

    def test_keep_open_never_starts_a_shutdown_and_asks_again(self):
        flow = self._begin()

        self.assertTrue(self.window.on_close_request())
        first = self._choice()
        first.emit("response", "keep")

        self.assertFalse(self.window.shutdown.exiting)
        self.assertFalse(self.window.shutdown.waiting)
        # The next close asks again instead of sneaking past.
        self.assertTrue(self.window.on_close_request())
        second = self._choice()
        self.assertIsNot(second, first)
        second.emit("response", "keep")

        self._finish_release(flow)

    def test_wm_or_session_close_goes_through_the_same_interception(self):
        """``Gtk.Window.close()`` is what a WM delete-event delivers."""
        flow = self._begin()

        # close() only consults close-request on a mapped window — an
        # unmapped one is destroyed outright, as no window manager could
        # ever close it in the first place.
        self.window.present()
        self.assertTrue(_wait_until(lambda: self.window.get_mapped()))

        self.window.close()
        choice = self._choice()
        choice.emit("response", "keep")
        self.assertFalse(self.window.shutdown.exiting)
        # The window survived the intercepted close.
        self.assertTrue(self.window.get_mapped())

        self._finish_release(flow)

    # -- cancel and exit --------------------------------------------------

    def test_cancel_and_exit_stops_the_child_and_waits_for_the_report(self):
        flow = self._begin()
        flow.ask_confirmation()
        flow.start_running()
        token = CancelToken()
        progress = TaskProgressDialog(
            self.window, cancel_token=token, flow=flow
        )
        self.window.coordinator.attach_dialog(progress)

        self.assertTrue(self.window.on_close_request())
        choice = self._choice()

        with patch.object(self.app, "quit") as quit_mock:
            choice.emit("response", "exit")

            # The cancel reached the real child process through the same
            # token the Cancel button uses, and the flow records CANCELLING
            # — but nothing quits until the worker's terminal report.
            self.assertTrue(token.cancelled)
            self.assertEqual(flow.state, FlowState.CANCELLING)
            self.assertTrue(self.window.shutdown.waiting)
            quit_mock.assert_not_called()

            # The worker reports the terminal state, as a real cancel does.
            self.window._finish_flow(flow, "cancelled")

            self.assertTrue(_wait_until(lambda: quit_mock.called))
            quit_mock.assert_called_once()

        self.assertFalse(self.window.shutdown.waiting)
        self.assertTrue(flow.terminal)
        self.assertIsNotNone(self._ui_state())

    def test_cancel_and_exit_before_anything_ran_quits_immediately(self):
        """A flow at confirmation time has nothing to reap: exit at once."""
        flow = self._begin()
        flow.ask_confirmation()

        self.assertTrue(self.window.on_close_request())
        choice = self._choice()

        with patch.object(self.app, "quit") as quit_mock:
            choice.emit("response", "exit")

        quit_mock.assert_called_once()
        self.assertEqual(flow.state, FlowState.CANCELLED)
        self.assertFalse(self.window.shutdown.waiting)

    def test_forced_destruction_while_cancelling_still_finishes(self):
        """A logout-style destroy must not trap the process mid-cancel.

        The window goes away before the worker reports; the armed poll
        still completes the shutdown (save state, quit) without raising.
        """
        flow = self._begin()
        flow.ask_confirmation()
        flow.start_running()
        token = CancelToken()
        progress = TaskProgressDialog(
            self.window, cancel_token=token, flow=flow
        )
        self.window.coordinator.attach_dialog(progress)

        self.assertTrue(self.window.on_close_request())
        choice = self._choice()

        with patch.object(self.app, "quit") as quit_mock:
            choice.emit("response", "exit")
            self.assertTrue(self.window.shutdown.waiting)

            # Forced teardown: destroy the window outright, bypassing
            # close-request entirely.
            self.window.destroy()
            # …and only then does the worker reach its terminal state.
            self.window._finish_flow(flow, "cancelled")

            self.assertTrue(_wait_until(lambda: quit_mock.called))
            quit_mock.assert_called_once()

        self.assertTrue(token.cancelled)
        self.assertTrue(flow.terminal)

    # -- app quit ---------------------------------------------------------

    def test_quit_action_is_intercepted_while_an_operation_runs(self):
        flow = self._begin()
        app = AppectorApp()
        app.window = self.window

        with patch.object(app, "quit") as quit_mock:
            app._on_quit()
            quit_mock.assert_not_called()
        choice = self._choice()

        # "Keep Open" keeps both the operation and the app alive, and the
        # next quit asks again.
        choice.emit("response", "keep")
        with patch.object(app, "quit") as quit_mock:
            app._on_quit()
            quit_mock.assert_not_called()
        self.assertIsNotNone(self.window.shutdown._choice)

        self._finish_release(flow)
        self.window.shutdown._discard_choice()


if __name__ == "__main__":
    unittest.main()
