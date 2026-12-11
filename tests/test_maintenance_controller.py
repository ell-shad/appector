"""A-01: the leftover purge workflow lives in MaintenanceController.

The extraction moved nine methods out of window.py; these tests drive
the controller through the real MainWindow: preview success, preview
failure (ASYNC-1 mapping — never raw stderr), selector routing, and the
purge result bookkeeping that clears marks and keeps the gate held while
the summary is on screen.

Everything needs ``gi`` and a display, so it skips headless and runs
under ``xvfb-run`` like the other GUI tests.
"""

import os
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from appector.actions import app_key
from appector.models import AppEntry
from appector.result import apt_lock_busy_message

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.controllers import maintenance
    from appector.window import MainWindow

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


def _application():
    """An unregistered Adw.Application: enough to parent a real window."""
    return Adw.Application(
        application_id=f"com.appector.appector.test.t{uuid.uuid4().hex}"
    )


def _inline_async(task, on_done=None, on_error=None, *, name="task",
                  cancellable=None):
    """The run_async contract, executed in-line: thread, then marshal."""
    try:
        result = task()
    except Exception as error:
        if on_error is not None:
            on_error(error)
        return None
    if on_done is not None:
        on_done(result)
    return None


def _leftover(package_id, name=None):
    return AppEntry(
        name=name or package_id,
        manager="Leftover",
        source="APT",
        package_id=package_id,
        version="1.0",
    )


class MainWindowHarness(unittest.TestCase):
    """Shared window/flow harness: temp state, mocked scans, inline async."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = _application()
        # The startup scan never finishes (the run_async mocks below),
        # so tests complete it explicitly before opening a flow.
        scan_patcher = patch("appector.window.run_async", Mock())
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)
        # A-01 seam 15: the scan flow lives in ScanningController.
        scan_flow_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_flow_patcher.start()
        self.addCleanup(scan_flow_patcher.stop)

        self.async_mock = Mock(side_effect=_inline_async)
        async_patcher = patch.object(
            maintenance, "run_async", self.async_mock
        )
        async_patcher.start()
        self.addCleanup(async_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)
        self.controller = self.window.maintenance

    def _destroy_window(self):
        pending = getattr(self.window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            self.window._search_debounce_id = None
        self.window.destroy()

    def _preview_patches(self, leftovers):
        """Patch everything the preview worker touches off the machine."""
        return (
            patch.object(
                maintenance, "scan_leftover_configs", return_value=leftovers
            ),
            patch.object(
                maintenance, "get_residual_conffile_details", return_value={}
            ),
            patch.object(
                maintenance, "get_removal_size_estimate", return_value=""
            ),
            patch.object(maintenance, "list_purge_backups", return_value=[]),
        )

@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class MaintenanceControllerTests(MainWindowHarness):
    def test_entry_runs_the_preview_and_reports_no_leftovers(self):
        scan, details, estimate, backups = self._preview_patches([])
        with scan, details, estimate, backups, patch.object(
            self.window, "show_message"
        ) as message:
            self.controller.on_leftover_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"), "leftover-preview"
        )
        title = message.call_args.args[0]
        self.assertEqual(title, "No leftover APT configurations")
        self.assertFalse(self.window.coordinator.busy)

    def test_preview_failure_shows_the_mapped_sentence_not_raw_stderr(self):
        raw = (
            "E: Unable to locate package frobnicator\n"
            "second line must never reach the dialog\n"
        )
        with patch.object(
            maintenance, "scan_leftover_configs", side_effect=OSError(raw)
        ), patch.object(
            maintenance, "get_residual_conffile_details", return_value={}
        ), patch.object(
            maintenance, "get_removal_size_estimate", return_value=""
        ), patch.object(
            maintenance, "list_purge_backups", return_value=[]
        ), patch.object(
            self.window, "show_message"
        ) as message:
            self.controller.on_leftover_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no failure shown"
            )

        title, text = message.call_args.args[0], message.call_args.args[1]
        self.assertEqual(title, "Leftover configuration check failed")
        self.assertIn("Unable to locate package frobnicator", text)
        self.assertNotIn("second line", text)
        self.assertFalse(self.window.coordinator.busy)

    def test_multiple_leftovers_route_through_the_selector(self):
        entries = [_leftover("oldpkg-one"), _leftover("oldpkg-two")]
        scan, details, estimate, backups = self._preview_patches(entries)
        holder = {"apps": entries, "callback": None}
        with scan, details, estimate, backups, patch.object(
            self.controller, "show_leftover_purge_select",
            return_value=(None, holder),
        ) as select, patch.object(
            self.controller, "_confirm_leftover_purge"
        ) as confirm:
            self.controller.on_leftover_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called),
                "selection never reached confirmation",
            )

        select.assert_called_once()
        selected = confirm.call_args.args[0]
        self.assertEqual(
            [app.package_id for app in selected],
            ["oldpkg-one", "oldpkg-two"],
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_single_leftover_skips_the_selector(self):
        entries = [_leftover("oldpkg-only")]
        scan, details, estimate, backups = self._preview_patches(entries)
        with scan, details, estimate, backups, patch.object(
            self.controller, "show_leftover_purge_select"
        ) as select, patch.object(
            self.controller, "_confirm_leftover_purge"
        ) as confirm:
            self.controller.on_leftover_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called),
                "single entry never reached confirmation",
            )

        select.assert_not_called()
        self.assertEqual(confirm.call_args.args[0], entries)

    def test_purge_success_clears_marks_and_holds_gate_for_the_summary(self):
        flow = self.window.begin_flow("residual purge")
        self.assertIsNotNone(flow)
        # Mirror start_purge_leftovers: consent was given, now it runs.
        flow.ask_confirmation()
        flow.start_running()

        key = app_key(_leftover("oldpkg-marked"))
        self.window.marked_keys.add(key)
        self.controller._pending_leftover_keys = [key]
        dialog = Mock()

        with patch.object(self.window, "reload") as reload_:
            self.controller.on_purge_leftovers_finished(
                flow, dialog, True, "Purged 1 package"
            )

        dialog.finish_results.assert_called_once_with("Purged 1 package")
        self.assertNotIn(key, self.window.marked_keys)
        reload_.assert_called_once()
        # The summary stays on screen: the gate releases on dialog close.
        self.assertTrue(self.window.coordinator.busy)

        self.window._release_flow(flow)
        self.assertFalse(self.window.coordinator.busy)

    def test_purge_failure_keeps_marks_and_reports_through_the_dialog(self):
        flow = self.window.begin_flow("residual purge")
        self.assertIsNotNone(flow)
        # Mirror start_purge_leftovers: consent was given, now it runs.
        flow.ask_confirmation()
        flow.start_running()

        key = app_key(_leftover("oldpkg-marked"))
        self.window.marked_keys.add(key)
        self.controller._pending_leftover_keys = [key]
        dialog = Mock()

        self.controller.on_purge_leftovers_finished(
            flow, dialog, False, "apt refused"
        )

        dialog.finish_failure.assert_called_once_with("apt refused")
        dialog.finish_results.assert_not_called()
        self.assertIn(key, self.window.marked_keys)
        self.assertTrue(self.window.coordinator.busy)

        self.window._release_flow(flow)

    def test_window_owns_the_controller(self):
        self.assertIs(self.controller.window, self.window)


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class CleanupFlowsControllerTests(MainWindowHarness):
    """Seam 2: autoremove and Flatpak runtime cleanup join the controller.

    Subclassing reuses the window/flow harness; each test drives one
    preview outcome and, where it reaches consent, the accept/decline
    verdict through the real flow gate.
    """

    def _which(self, path):
        # CI images may not ship flatpak; the check is shutil.which only.
        return patch.object(
            maintenance, "shutil", Mock(which=Mock(return_value=path))
        )

    def test_autoremove_preview_without_packages_reports_clean(self):
        with self._which("/usr/bin/apt-get"), patch.object(
            maintenance, "get_apt_autoremove_preview",
            return_value=(True, [], "", "", None),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_autoremove_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertEqual(message.call_args.args[0], "No orphaned packages")
        self.assertFalse(self.window.coordinator.busy)

    def test_autoremove_failure_maps_raw_output_to_busy_wording(self):
        raw = (
            "E: Could not get lock /var/lib/dpkg/lock-frontend (apt)\n"
            "noise line must never reach the dialog\n"
        )
        with self._which("/usr/bin/apt-get"), patch.object(
            maintenance, "get_apt_autoremove_preview",
            return_value=(False, [], "", raw, None),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_autoremove_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no failure shown"
            )

        title, text = message.call_args.args[0], message.call_args.args[1]
        self.assertEqual(title, "Autoremove check failed")
        self.assertEqual(
            text, apt_lock_busy_message("the Autoremove check run")
        )
        self.assertNotIn("noise line", text)
        self.assertFalse(self.window.coordinator.busy)

    def test_autoremove_decline_after_preview_releases_the_gate(self):
        with self._which("/usr/bin/apt-get"), patch.object(
            maintenance, "get_apt_autoremove_preview",
            return_value=(True, ["leaf-a", "leaf-b"], "10 MB freed", "", None),
        ), patch.object(self.window, "_show_confirm_dialog") as confirm:
            self.controller.on_autoremove_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )

        title, message, label = confirm.call_args.args[:3]
        self.assertEqual(title, "Remove 2 orphaned packages?")
        self.assertEqual(label, "Remove")
        self.assertIn("leaf-a", message)
        self.assertIn("10 MB freed", message)
        # The preview dialog closed with release=False: consent decides.
        self.assertTrue(self.window.coordinator.busy)

        confirm.call_args.kwargs["on_decline"]()
        self.assertFalse(self.window.coordinator.busy)

    def test_autoremove_accept_runs_the_removal_and_reports_success(self):
        with self._which("/usr/bin/apt-get"), patch.object(
            maintenance, "get_apt_autoremove_preview",
            return_value=(True, ["leaf-a"], "", "", None),
        ), patch.object(self.window, "_show_confirm_dialog") as confirm, \
                patch.object(
                    maintenance, "execute_apt_autoremove",
                    return_value=(True, "Removed 1 package"),
                ) as execute, patch.object(
                    self.window, "reload"
                ) as reload_, patch.object(
                    self.window, "show_message"
                ) as message:
            self.controller.on_autoremove_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            confirm.call_args.args[3]()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        execute.assert_called_once()
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"), "autoremove"
        )
        reload_.assert_called_once()
        self.assertEqual(message.call_args.args[0], "Cleanup finished")

    def test_flatpak_preview_without_runtimes_reports_clean(self):
        with self._which("/usr/bin/flatpak"), patch.object(
            maintenance, "get_flatpak_unused_preview",
            return_value=(True, "", ""),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_flatpak_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertEqual(message.call_args.args[0], "No unused runtimes")
        self.assertFalse(self.window.coordinator.busy)

    def test_flatpak_check_failure_maps_raw_output(self):
        raw = "error: command failed\nsecond line must not appear"
        with self._which("/usr/bin/flatpak"), patch.object(
            maintenance, "get_flatpak_unused_preview",
            return_value=(False, "", raw),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_flatpak_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no failure shown"
            )

        title, text = message.call_args.args[0], message.call_args.args[1]
        self.assertEqual(title, "Flatpak check failed")
        self.assertIn("command failed", text)
        self.assertNotIn("second line", text)
        self.assertFalse(self.window.coordinator.busy)

    def test_flatpak_cleanup_accept_runs_the_cleanup(self):
        with self._which("/usr/bin/flatpak"), patch.object(
            maintenance, "get_flatpak_unused_preview",
            return_value=(True, "org.foo.Bar", ""),
        ), patch.object(self.window, "_show_confirm_dialog") as confirm, \
                patch.object(
                    maintenance, "execute_flatpak_unused_cleanup",
                    return_value=(True, "Removed 1 runtime"),
                ) as execute, patch.object(
                    self.window, "reload"
                ) as reload_, patch.object(
                    self.window, "show_message"
                ) as message:
            self.controller.on_flatpak_cleanup_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            title, _body, label = confirm.call_args.args[:3]
            self.assertEqual(title, "Remove unused Flatpak runtimes?")
            self.assertEqual(label, "Clean Up")
            confirm.call_args.args[3]()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        execute.assert_called_once()
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"), "flatpak-cleanup"
        )
        reload_.assert_called_once()
        self.assertEqual(message.call_args.args[0], "Cleanup finished")


if __name__ == "__main__":
    unittest.main()
