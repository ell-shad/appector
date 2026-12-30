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
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from appector import app_leftovers, cleanup_rules, settings
from appector.actions import app_key
from appector.flow import FlowState
from appector.models import AppEntry
from appector.result import apt_lock_busy_message

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, Gdk, GLib, Gtk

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


def _walk(widget):
    """Depth-first yield of every descendant widget (tests assert on trees)."""
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _walk(child)
        child = child.get_next_sibling()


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

    def test_the_cleanup_warning_matches_the_shipped_features(self):
        # The old warning claimed Appector "does not yet provide a
        # complete backup or one-click restore system" — purge backups,
        # Undo last purge and Restore conffiles have since shipped, so
        # the warning must describe the real residual risk instead.
        self.controller.on_cleanup_residuals_clicked()

        dialogs = [
            window
            for window in Gtk.Window.list_toplevels()
            if isinstance(window, Gtk.Dialog)
            and window.get_title() == "Residual configurations"
        ]
        self.assertEqual(len(dialogs), 1, "cleanup dialog was not shown")
        dialog = dialogs[0]
        try:
            texts = []

            def collect(widget):
                if isinstance(widget, Gtk.Label):
                    texts.append(widget.get_text() or "")
                child = widget.get_first_child()
                while child is not None:
                    collect(child)
                    child = child.get_next_sibling()

            collect(dialog)
            warning = next(
                (text for text in texts if text.startswith("These cleanup")),
                None,
            )
            self.assertIsNotNone(warning, "warning label missing")
            # What shipped: automatic conffile backups with in-dialog
            # restore entry points.
            self.assertIn("not backed up", warning)
            self.assertIn("Undo last purge…", warning)
            self.assertIn("Restore conffiles…", warning)
            # What must no longer be claimed.
            self.assertNotIn("does not yet provide", warning)
            self.assertNotIn("experimental", warning)
        finally:
            dialog.destroy()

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

    def test_autoremove_over_the_limit_asks_to_remove_anyway(self):
        packages = [f"pkg{index}" for index in range(101)]
        plan = maintenance.Plan(action="autoremove", package_ids=[],
                                removed_preview=list(packages))

        with self._which("/usr/bin/apt-get"), patch.object(
            maintenance, "get_apt_autoremove_preview",
            return_value=(True, packages, "", "", plan),
        ), patch.object(self.window, "_show_confirm_dialog") as confirm, \
                patch.object(
                    maintenance, "execute_apt_autoremove",
                    return_value=(True, "Removed 101 packages"),
                ) as execute, patch.object(
                    self.window, "reload"
                ) as reload_, patch.object(
                    self.window, "show_message"
                ) as message:
            self.controller.on_autoremove_clicked()
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            title, body, label = confirm.call_args.args[:3]
            self.assertEqual(label, "Remove anyway")
            self.assertEqual(title, "Remove 101 orphaned packages?")
            self.assertIn("safety limit", body)
            self.assertFalse(plan.cap_override)

            confirm.call_args.args[3]()
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        # The destructive press bound the consent; the very same plan —
        # flag inside the hash — is what ran.
        self.assertTrue(plan.cap_override)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.kwargs.get("plan"), plan)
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



@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class Phase6ActionGuiTests(MainWindowHarness):
    """The GUI half of the three plan-bound Phase 6 helper actions
    (roadmap 6.4e restore-conffiles, 6.4g undo, 6.4f enable-apt-repo)."""

    def _summary(self, packages=("demo-pkg",), status="complete",
                 name="20261220-1"):
        return {
            "name": name,
            "path": f"/var/backups/appector/0/{name}",
            "created_at": "2026-12-20T12:00:00+00:00",
            "status": status,
            "packages": list(packages),
            "backed_up": 1,
            "files": [{"path": "/etc/demo.conf", "package": "demo-pkg"}],
        }

    # -- entry points -------------------------------------------------

    def test_the_menu_offers_enabling_an_apt_repository(self):
        labels = []
        menu = self.window.primary_menu_btn.get_menu_model()

        def collect(model):
            for index in range(model.get_n_items()):
                section = model.get_item_link(index, "section")
                if section is not None:
                    collect(section)
                    continue
                submenu = model.get_item_link(index, "submenu")
                if submenu is not None:
                    collect(submenu)
                    continue
                label = model.get_item_attribute_value(
                    index, "label", GLib.VariantType.new("s")
                )
                if label is not None:
                    labels.append(label.get_string())

        collect(menu)
        self.assertIn("Enable APT repository…", labels)

    def test_the_menu_action_routes_to_the_maintenance_controller(self):
        self.assertTrue(hasattr(self.window, "action_enable_apt_repo"))
        with patch.object(
            self.controller, "on_enable_apt_repo_clicked"
        ) as target:
            self.window.action_enable_apt_repo.activate(None)
        target.assert_called_once()

    def test_undo_without_a_backup_reports_nothing_to_undo(self):
        self.window.show_message = Mock()
        with patch.object(
            maintenance, "get_purge_backup_summaries", return_value=[]
        ):
            self.controller.on_undo_last_purge_clicked()
        self.window.show_message.assert_called_once()
        self.assertEqual(
            self.window.show_message.call_args.args[0], "Nothing to undo"
        )

    def test_restore_of_an_empty_backup_reports_nothing_to_restore(self):
        self.window.show_message = Mock()
        self.controller.on_restore_purge_backup_clicked(
            {"packages": [], "path": "/var/backups/appector/0/x"}
        )
        self.window.show_message.assert_called_once()
        self.assertEqual(
            self.window.show_message.call_args.args[0], "Nothing to restore"
        )

    # -- plan previews --------------------------------------------------

    def test_restore_opens_a_plan_bound_to_the_backup_packages(self):
        flow = self.window.begin_flow("conffile restore")
        self.assertIsNotNone(flow)
        summary = self._summary()

        with patch.object(maintenance, "ConfirmPlanDialog") as dialog_cls:
            dialog_cls.return_value._on_confirm = None
            self.controller._show_conffile_restore_plan(
                flow, summary, summary["packages"], summary["path"],
                None,
            )

        kwargs = dialog_cls.call_args.kwargs
        self.assertEqual(kwargs["confirm_label"], "Restore")
        self.assertEqual(kwargs["selected"], summary["packages"])
        self.assertTrue(kwargs["destructive"])
        # U2: the consent button waits on the estimate — restoring
        # frees nothing and must say so instead of spinning forever.
        estimate = dialog_cls.return_value.set_disk_estimate
        estimate.assert_called_once()
        self.assertIn("No space is freed", estimate.call_args.args[0])
        self.window._release_flow(flow)

    def test_undo_opens_a_plan_bound_to_the_newest_backup(self):
        flow = self.window.begin_flow("undo purge")
        self.assertIsNotNone(flow)
        summary = self._summary()

        with patch.object(maintenance, "ConfirmPlanDialog") as dialog_cls:
            dialog_cls.return_value._on_confirm = None
            self.controller._show_undo_plan(flow, summary, summary["packages"],
                                            None)

        kwargs = dialog_cls.call_args.kwargs
        self.assertEqual(kwargs["confirm_label"], "Undo purge")
        self.assertEqual(kwargs["selected"], summary["packages"])
        estimate = dialog_cls.return_value.set_disk_estimate
        estimate.assert_called_once()
        self.assertIn("No space is freed", estimate.call_args.args[0])
        self.window._release_flow(flow)

    def test_the_residual_purge_plan_warns_over_the_cap(self):
        flow = self.window.begin_flow("residual purge")
        self.assertIsNotNone(flow)
        packages = [f"pkg{index}" for index in range(101)]
        details = {package_id: [] for package_id in packages}

        with patch.object(
            maintenance, "ConfirmPlanDialog"
        ) as dialog_cls, patch.object(
            maintenance, "list_purge_backups", return_value=[]
        ):
            dialog_cls.return_value._on_confirm = None
            self.controller._show_leftover_purge_plan(
                [], packages, details, True, "simulated", "",
                sim_purged=list(packages), flow=flow,
            )

            kwargs = dialog_cls.call_args.kwargs
            self.assertEqual(kwargs["confirm_label"], "Purge anyway")
            self.assertTrue(
                any("safety limit" in text for text in kwargs["warnings"]),
                "the safety-limit sentence must travel in the warnings",
            )
        self.window._release_flow(flow)

    def test_the_residual_purge_plan_keeps_its_plain_label_below_the_cap(self):
        flow = self.window.begin_flow("residual purge")
        self.assertIsNotNone(flow)

        with patch.object(
            maintenance, "ConfirmPlanDialog"
        ) as dialog_cls, patch.object(
            maintenance, "list_purge_backups", return_value=[]
        ):
            dialog_cls.return_value._on_confirm = None
            self.controller._show_leftover_purge_plan(
                [], ["pkg-a"], {"pkg-a": []}, True, "simulated", "",
                sim_purged=["pkg-a"], flow=flow,
            )

            self.assertEqual(
                dialog_cls.call_args.kwargs["confirm_label"], "Purge"
            )
        self.window._release_flow(flow)

    def test_the_residual_purge_worker_forwards_the_over_cap_consent(self):
        flow = self.window.begin_flow("residual purge")
        self.assertIsNotNone(flow)
        flow.ask_confirmation()
        flow.start_running()
        dialog = Mock()

        with patch.object(
            maintenance, "purge_leftover_configs",
            return_value=(True, "Residual configuration purged."),
        ) as purge:
            self._run_worker(
                self.controller.purge_leftover_worker, dialog,
                flow, dialog, ["pkg-a"], True,
            )

        self.assertEqual(purge.call_args.args[0], ["pkg-a"])
        self.assertIs(purge.call_args.kwargs.get("cap_override"), True)
        dialog.finish_results.assert_called_once()
        self.window._release_flow(flow)

    def test_the_repo_preview_shows_the_source_line_it_will_write(self):
        with patch.object(maintenance, "ConfirmPlanDialog") as dialog_cls:
            dialog_cls.return_value._on_confirm = None
            self.controller._confirm_enable_apt_repo(
                "https://example.com/deb", "https://example.com/key.asc"
            )

        self.assertIsNotNone(dialog_cls.call_args)
        kwargs = dialog_cls.call_args.kwargs
        notes = "\n".join(kwargs["notes"])
        self.assertIn("deb [signed-by=", notes)
        self.assertIn("https://example.com/deb", notes)
        # U2: adding a source frees nothing — say that, don't spin.
        estimate = dialog_cls.return_value.set_disk_estimate
        estimate.assert_called_once()
        self.assertIn("No space is freed", estimate.call_args.args[0])
        flow = self.window.coordinator.flow
        self.assertIsNotNone(flow)
        self.window._release_flow(flow)

    # -- URL validation --------------------------------------------------

    def test_repo_url_validation_mirrors_the_helper_rule(self):
        validate = self.controller._validate_repo_url
        self.assertIsNone(validate("https://example.com/deb", "url"))
        self.assertIsNotNone(validate("", "url"))
        self.assertIsNotNone(validate("http://example.com/deb", "url"))
        self.assertIsNotNone(validate("https://example.com/deb evil", "url"))
        self.assertIsNotNone(validate("https://ex\nample.com", "url"))
        self.assertIsNotNone(validate("https://x/" + "a" * 600, "url"))

    # -- workers and result handling --------------------------------------

    def _run_worker(self, worker, dialog, *args):
        worker(*args)
        self.assertTrue(
            _wait_until(lambda: dialog.finish_results.called
                        or dialog.finish_failure.called),
            "the worker never reported a result",
        )

    def test_undo_success_reports_through_the_dialog(self):
        flow = self.window.begin_flow("undo purge")
        flow.ask_confirmation()
        flow.start_running()
        dialog = Mock()
        plan = maintenance.Plan(action="undo-last-operation",
                                package_ids=["demo-pkg"])

        with patch.object(
            maintenance, "undo_last_operation",
            return_value=SimpleNamespace(ok=True,
                                         message="Restored 1 conffile(s)."),
        ):
            self._run_worker(
                self.controller.undo_last_purge_worker, dialog,
                flow, dialog, ["demo-pkg"], plan,
            )

        dialog.finish_results.assert_called_once_with("Restored 1 conffile(s).")
        self.assertFalse(flow.terminal is False)
        self.window._release_flow(flow)

    def test_undo_helper_unavailable_is_reported_as_a_failure(self):
        flow = self.window.begin_flow("undo purge")
        flow.ask_confirmation()
        flow.start_running()
        dialog = Mock()
        plan = maintenance.Plan(action="undo-last-operation",
                                package_ids=["demo-pkg"])

        with patch.object(
            maintenance, "undo_last_operation",
            side_effect=maintenance.HelperUnavailable("pkexec is missing"),
        ):
            self._run_worker(
                self.controller.undo_last_purge_worker, dialog,
                flow, dialog, ["demo-pkg"], plan,
            )

        dialog.finish_failure.assert_called_once()
        self.assertIn("pkexec", dialog.finish_failure.call_args.args[0])
        self.window._release_flow(flow)

    def test_restore_failure_is_reported_through_the_dialog(self):
        flow = self.window.begin_flow("conffile restore")
        flow.ask_confirmation()
        flow.start_running()
        dialog = Mock()
        plan = maintenance.Plan(action="restore-conffiles",
                                package_ids=["demo-pkg"])

        with patch.object(
            maintenance, "restore_conffiles",
            return_value=SimpleNamespace(ok=False,
                                         message="No pre-purge backup found"),
        ):
            self._run_worker(
                self.controller.restore_conffiles_worker, dialog,
                flow, dialog, ["demo-pkg"], plan, "/var/backups/appector/0/x",
            )

        dialog.finish_failure.assert_called_once()
        self.assertIn("No pre-purge backup", dialog.finish_failure.call_args.args[0])
        self.window._release_flow(flow)

    def test_repo_enable_success_reports_through_the_dialog(self):
        flow = self.window.begin_flow("enable apt repo")
        flow.ask_confirmation()
        flow.start_running()
        dialog = Mock()

        with patch.object(
            maintenance, "enable_apt_repo",
            return_value=SimpleNamespace(ok=True,
                                         message="APT repository enabled."),
        ):
            self._run_worker(
                self.controller.enable_apt_repo_worker, dialog,
                flow, dialog, "https://example.com/deb", None,
            )

        dialog.finish_results.assert_called_once_with("APT repository enabled.")
        self.window._release_flow(flow)


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class UserCleanupFlowTests(MainWindowHarness):
    """Roadmap §13.5: user-scoped cleaners run in-process, no helper.

    The chooser offers catalogue rules (never paths), the preview runs
    against this user's own trash under a temp ``XDG_DATA_HOME``, and
    consent — plus the keep list from Settings — decides what is
    actually deleted.
    """

    def setUp(self):
        super().setUp()
        data_home = tempfile.TemporaryDirectory()
        self.addCleanup(data_home.cleanup)
        self.data_home = data_home.name
        env_patcher = patch.dict(
            os.environ, {"XDG_DATA_HOME": self.data_home}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        # The state home changed under the settings cache: reload it.
        settings.reset()
        self.addCleanup(settings.reset)

    def _trash_file(self, name):
        files = Path(self.data_home) / "Trash" / "files"
        files.mkdir(parents=True, exist_ok=True)
        path = files / name
        path.write_text("x" * 10, encoding="utf-8")
        info = Path(self.data_home) / "Trash" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / f"{name}.trashinfo").write_text(
            "[Trash Info]\nPath=/somewhere\n", encoding="utf-8"
        )
        return path

    def _open_chooser(self, apt_path):
        """Build the chooser for real, present it, and hand it back.

        ``Adw.Dialog`` only materializes its widget tree on present, so
        the test presents unparented — the same tree the user sees,
        without depending on the harness window being mapped.
        """
        presented = []
        real_present = maintenance.Adw.Dialog.present

        def record(dialog, *_args, **_kwargs):
            presented.append(dialog)
            real_present(dialog)

        with patch.object(
            maintenance.Adw.Dialog, "present", record
        ), patch.object(maintenance.shutil, "which", return_value=apt_path):
            self.controller.on_package_cleanup_clicked()

        self.assertTrue(presented, "the chooser was never presented")
        dialog = presented[0]
        self.addCleanup(self._close_quietly, dialog)
        return dialog

    @staticmethod
    def _close_quietly(dialog):
        try:
            if dialog.get_mapped() or dialog.get_root() is not None:
                dialog.close()
        except Exception:
            pass

    @staticmethod
    def _chooser_rows(dialog):
        """Every choice row, keyed by the catalogue id on its name."""
        return {
            widget.get_name(): widget
            for widget in _walk(dialog)
            if isinstance(widget, Adw.ActionRow)
        }

    def test_the_chooser_offers_user_rules_even_without_apt(self):
        dialog = self._open_chooser(None)
        rows = self._chooser_rows(dialog)

        self.assertIn("user-trash", rows)
        self.assertIn("thumbnails", rows)
        self.assertNotIn("apt-cache", rows, "no APT rules without apt-get")
        # The two extra flows always ride along.
        self.assertIn("app-leftovers", rows)
        self.assertIn("cleanup-residuals", rows)
        # The safe answer stays a real, reachable button.
        button_labels = [
            child.get_label()
            for widget in _walk(dialog)
            if isinstance(widget, Gtk.Button)
            for child in [widget.get_first_child()]
            if isinstance(child, Gtk.Label)
        ]
        self.assertIn("Cancel", button_labels)

    def test_the_chooser_is_a_closable_readable_dialog(self):
        dialog = self._open_chooser(None)

        # The reported bug: as an alert the chooser rendered 300 px wide
        # with no close control. The dialog pins a readable width and
        # libadwaita supplies exactly one framework close button.
        self.assertGreaterEqual(dialog.get_content_width(), 480)
        close_controls = [
            widget
            for widget in _walk(dialog)
            if isinstance(widget, Gtk.Button)
            and widget.get_action_name() in ("window.close", "sheet.close")
        ]
        self.assertEqual(
            len(close_controls), 1, "expected one framework close control"
        )
        # The keyboard default: a reflexive Enter presses Cancel, not
        # the first cleaner in the list.
        focus = dialog.get_focus()
        self.assertIsInstance(focus, Gtk.Button)
        self.assertEqual(focus.get_label(), "Cancel")

    def test_the_chooser_offers_system_rules_when_apt_exists(self):
        rows = self._chooser_rows(self._open_chooser("/usr/bin/apt-get"))

        self.assertIn("apt-cache", rows)
        self.assertIn("user-trash", rows)

    @staticmethod
    def _chooser_search(dialog):
        """The type-ahead entry atop the chooser, if it has one."""
        for widget in _walk(dialog):
            if isinstance(widget, Gtk.SearchEntry):
                return widget
        return None

    @staticmethod
    def _visible_rows(dialog):
        return {
            name
            for name, row in UserCleanupFlowTests._chooser_rows(dialog).items()
            if row.get_visible()
        }

    @staticmethod
    def _heading_visible(dialog, title):
        for widget in _walk(dialog):
            if (
                isinstance(widget, Gtk.Label)
                and widget.get_label() == title
            ):
                return widget.get_visible()
        return None

    def test_the_chooser_filters_its_rows_as_you_type(self):
        # N-2: type-ahead over title and summary; an emptied section
        # (heading included) disappears with it.
        dialog = self._open_chooser(None)
        search = self._chooser_search(dialog)
        self.assertIsNotNone(search, "no filter entry atop the chooser")

        search.set_text("residual")
        visible = self._visible_rows(dialog)
        self.assertEqual(visible, {"cleanup-residuals"})
        self.assertFalse(
            self._heading_visible(dialog, "Your files"),
            "a section with no matches kept its heading",
        )
        self.assertTrue(self._heading_visible(dialog, "Other"))

        # The summary half of the contract: matching works there too.
        search.set_text("config files")
        self.assertEqual(self._visible_rows(dialog), {"cleanup-residuals"})

        search.set_text("zzz-no-such-option")
        self.assertEqual(self._visible_rows(dialog), set())
        no_match = [
            widget
            for widget in _walk(dialog)
            if isinstance(widget, Gtk.Label)
            and widget.get_label() == "No options match your filter."
        ]
        self.assertTrue(no_match and no_match[0].get_visible())

        search.set_text("")
        self.assertIn("thumbnails", self._visible_rows(dialog))
        self.assertIn("app-leftovers", self._visible_rows(dialog))
        self.assertTrue(self._heading_visible(dialog, "Your files"))
        self.assertFalse(no_match[0].get_visible())

    def test_escape_clears_the_filter_before_it_closes_the_dialog(self):
        dialog = self._open_chooser(None)
        search = self._chooser_search(dialog)
        escape = search.escape_controller
        search.set_text("residual")

        with patch.object(dialog, "close") as close:
            handled = escape.emit("key-pressed", Gdk.KEY_Escape, 0, 0)

        # First Escape: consumed by the entry, filter cleared, dialog
        # still open — only the next one reaches the dialog.
        self.assertTrue(handled)
        self.assertEqual(search.get_text(), "")
        close.assert_not_called()
        self.assertIn("thumbnails", self._visible_rows(dialog))

        with patch.object(dialog, "close") as close:
            handled = escape.emit("key-pressed", Gdk.KEY_Escape, 0, 0)

        # Second Escape: nothing left to clear, so it falls through to
        # the dialog's own Escape handling and closes it.
        self.assertFalse(handled)
        close.assert_not_called()

    def test_activating_a_choice_dispatches_without_closing_the_chooser(self):
        # The chooser stays open after a cleaner: one pass over several
        # options must not reopen it each time.
        dialog = self._open_chooser(None)
        rows = self._chooser_rows(dialog)

        with patch.object(
            self.controller, "on_app_leftovers_clicked"
        ) as leftovers, patch.object(dialog, "close") as close:
            rows["app-leftovers"].emit("activated")

        close.assert_not_called()
        leftovers.assert_called_once()

    def test_the_chooser_offers_system_leftovers(self):
        # Roadmap §14 N-9: the root-side scan is a first-class choice,
        # announced as administrator work before it is ever picked.
        dialog = self._open_chooser(None)
        rows = self._chooser_rows(dialog)

        self.assertIn("system-leftovers", rows)
        self.assertIn("outside your home", rows["system-leftovers"].get_subtitle())
        self.assertIn("administrator", rows["system-leftovers"].get_subtitle())

        with patch.object(
            self.controller, "on_system_leftovers_clicked"
        ) as handler, patch.object(dialog, "close") as close:
            rows["system-leftovers"].emit("activated")

        close.assert_not_called()
        handler.assert_called_once()

    def test_pressing_the_shortcut_again_raises_the_open_chooser(self):
        # The chooser stays open between cleaners, so the shortcut's
        # normal second press must raise it — never stack a second one.
        presented = []
        real_present = maintenance.Adw.Dialog.present

        def record(dialog, *_args, **_kwargs):
            presented.append(dialog)
            real_present(dialog)

        with patch.object(
            maintenance.Adw.Dialog, "present", record
        ), patch.object(maintenance.shutil, "which", return_value=None):
            self.controller.on_package_cleanup_clicked()
            self.controller.on_package_cleanup_clicked()

        self.assertEqual(
            len(presented), 2, "the second press did not present anything"
        )
        self.assertIs(
            presented[0],
            presented[1],
            "an open chooser must be raised, not rebuilt",
        )
        self.addCleanup(self._close_quietly, presented[0])

    def test_a_closed_chooser_is_rebuilt_on_the_next_open(self):
        first = self._open_chooser(None)
        # "closed" is what clears the reference; the identity check
        # keeps a late close from an older chooser dropping the current.
        first.emit("closed")

        presented = []
        real_present = maintenance.Adw.Dialog.present

        def record(dialog, *_args, **_kwargs):
            presented.append(dialog)
            real_present(dialog)

        with patch.object(
            maintenance.Adw.Dialog, "present", record
        ), patch.object(maintenance.shutil, "which", return_value=None):
            self.controller.on_package_cleanup_clicked()

        self.assertEqual(len(presented), 1)
        self.assertIsNot(
            presented[0], first, "a closed chooser must not be re-raised"
        )
        self.addCleanup(self._close_quietly, presented[0])

    def test_dismissing_the_chooser_dispatches_nothing(self):
        flow_patcher = patch.object(self.window, "begin_flow")
        with flow_patcher as begin:
            dialog = self._open_chooser(None)
            dialog.close()  # Cancel / Escape / the header close button
        begin.assert_not_called()

    def test_an_unknown_response_never_starts_a_cleaner(self):
        flow_patcher = patch.object(self.window, "begin_flow")
        with flow_patcher as begin:
            self.controller._on_package_cleanup_chosen("cancel")
            self.controller._on_package_cleanup_chosen("../../etc")
        begin.assert_not_called()

    def test_user_cleanup_previews_confirms_and_deletes(self):
        victim = self._trash_file("old.txt")

        with patch.object(
            self.window, "_show_confirm_dialog"
        ) as confirm, patch.object(self.window, "show_message") as message:
            self.controller._on_package_cleanup_chosen("user-trash")
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            title, body, label = confirm.call_args.args[:3]
            self.assertEqual(title, "Clean Trash?")
            self.assertEqual(label, "Clean")
            self.assertIn("file(s)", body)
            confirm.call_args.args[3]()  # accept

            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertFalse(victim.exists(), "the trashed file must be gone")
        self.assertEqual(message.call_args.args[0], "Cleanup finished")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"), "cleanup"
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_declining_the_cleanup_deletes_nothing_and_frees_the_gate(self):
        victim = self._trash_file("keep.txt")

        with patch.object(
            self.window, "_show_confirm_dialog"
        ) as confirm:
            self.controller._on_package_cleanup_chosen("user-trash")
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            confirm.call_args.kwargs["on_decline"]()

        self.assertTrue(victim.exists(), "declining must delete nothing")
        self.assertFalse(self.window.coordinator.busy)

    def test_the_keep_list_from_settings_survives_the_cleanup(self):
        protected = self._trash_file("protected.txt")
        doomed = self._trash_file("doomed.txt")
        settings.update(cleanup_keep_paths=[str(protected)])

        with patch.object(
            self.window, "_show_confirm_dialog"
        ) as confirm, patch.object(self.window, "show_message") as message:
            self.controller._on_package_cleanup_chosen("user-trash")
            self.assertTrue(
                _wait_until(lambda: confirm.called), "no consent dialog"
            )
            # The keep list is announced before consent, not sprung after.
            self.assertIn(str(protected), confirm.call_args.args[1])
            confirm.call_args.args[3]()

            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertTrue(protected.exists(), "the keep list must hold")
        self.assertFalse(doomed.exists(), "everything else is removable")

    def test_a_capped_preview_refuses_instead_of_half_deleting(self):
        first = self._trash_file("one.txt")
        second = self._trash_file("two.txt")
        rule = replace(
            cleanup_rules.RULES["user-trash"],
            title="Trash",
            max_files=1,
        )

        with patch.object(self.window, "show_message") as message:
            self.controller._start_user_cleanup(rule)

            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        title, text = message.call_args.args[0], message.call_args.args[1]
        self.assertEqual(title, "Too many files to clean")
        self.assertIn("Nothing was deleted", text)
        self.assertTrue(first.exists() and second.exists())
        self.assertFalse(self.window.coordinator.busy)

    def test_an_empty_trash_reports_nothing_to_do(self):
        with patch.object(self.window, "show_message") as message:
            self.controller._on_package_cleanup_chosen("user-trash")

            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        self.assertEqual(message.call_args.args[0], "Nothing to clean up")
        self.assertFalse(self.window.coordinator.busy)


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class AppLeftoverFlowTests(MainWindowHarness):
    """Roadmap §13.6: leftovers are found, picked, confirmed and removed.

    The scan, the re-verify and the delete are patched at the module
    seam; what these tests own is the flow: consent decides, declining
    deletes nothing, a failed folder ends the flow failed with its
    dialog up for review, and the gate is freed on every path out.
    """

    def setUp(self):
        super().setUp()
        settings.reset()
        self.addCleanup(settings.reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "org.example.App"
        self.root.mkdir()
        (self.root / "data.bin").write_bytes(b"x" * 16)

    @staticmethod
    def _leftover(root):
        return app_leftovers.Leftover(
            path=str(root),
            kind=app_leftovers.KIND_FLATPAK,
            name="org.example.App",
            files=1,
            bytes=16,
        )

    def _scan_finds(self, leftovers, warnings=()):
        """Patch the scan (the only thing that touches the machine)."""
        return patch.object(
            maintenance.app_leftovers,
            "find_leftovers",
            return_value=(list(leftovers), list(warnings)),
        )

    @staticmethod
    def _plan_dialog():
        """The plan is a widget: patch it and read back its calls."""
        return patch.object(maintenance, "ConfirmPlanDialog")

    def test_no_leftovers_reports_and_frees_the_gate(self):
        with self._scan_finds([]) as find, patch.object(
            self.window, "show_message"
        ) as message:
            self.controller.on_app_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: message.called), "no report"
            )

        find.assert_called_once()
        self.assertEqual(message.call_args.args[0], "No leftover files")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "app-leftover-scan",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_leftovers_are_picked_confirmed_and_removed(self):
        leftover = self._leftover(self.root)
        with self._scan_finds([leftover]), self._plan_dialog() as plan_cls, \
                patch.object(
                    maintenance.app_leftovers,
                    "reverify",
                    side_effect=lambda items: (list(items), []),
                ) as reverify, patch.object(
                    maintenance.app_leftovers,
                    "clean",
                    return_value=(True, 1, 16, ""),
                ) as clean, patch.object(
                    self.window, "show_message"
                ) as message:
            self.controller.on_app_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )

            # The plan carries the checkable rows, one per folder.
            plan = plan_cls.return_value
            selection = plan_cls.call_args.kwargs["extra_widget"]
            self.assertEqual(selection.__class__.__name__, "LeftoverSelection")
            self.assertEqual(len(selection.selected()), 1)

            plan._on_confirm()  # consent
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        reverify.assert_called_once()
        clean.assert_called_once()
        self.assertEqual(clean.call_args.args[0], leftover)
        self.assertEqual(message.call_args.args[0], "Leftover files removed")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "app-leftover-remove",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_declining_the_plan_deletes_nothing(self):
        leftover = self._leftover(self.root)
        with self._scan_finds([leftover]), self._plan_dialog() as plan_cls, \
                patch.object(
                    maintenance.app_leftovers, "clean"
                ) as clean:
            self.controller.on_app_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )
            self.assertTrue(
                self.window.coordinator.busy, "the gate must be held"
            )

            # Closing the plan without pressing Remove runs the decline
            # path: the flow ends cancelled and nothing is touched.
            plan_cls.return_value.connect.call_args.args[1]()
            self.assertTrue(
                _wait_until(lambda: not self.window.coordinator.busy),
                "declining must free the gate",
            )

        clean.assert_not_called()
        self.assertTrue(self.root.exists(), "declining deletes nothing")

    def test_incremental_merge_keeps_same_key_rows_with_different_details(self):
        from appector.models import AppEntry
        first = AppEntry(
            name="Sheet 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/sheet-2024.desktop",
            exec_name="sheet24free",
        )
        second = AppEntry(
            name="Doc 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/doc-2024.desktop",
            exec_name="doc24free",
        )
        with patch.object(self.window, "show_message"):
            self.window.populate_apps([first, second])
            self.assertTrue(
                _wait_until(
                    lambda: self.window.selection.get_n_items() == 2
                ),
                "both rows must be present after populate",
            )
            # Second scan with the same rows: both must survive the merge.
            self.window.scanning.populate_apps(
                [first, second],
                source_status=("APT", "ok", ""),
                incremental=True,
            )
            self.assertTrue(
                _wait_until(
                    lambda: self.window.selection.get_n_items() == 2
                ),
                "incremental merge must not drop the second row",
            )

    def test_get_marked_entries_dedups_by_key_for_multi_launcher_packages(self):
        from appector.models import AppEntry
        first = AppEntry(
            name="Sheet 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/sheet-2024.desktop",
            exec_name="sheet24free",
        )
        second = AppEntry(
            name="Doc 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/doc-2024.desktop",
            exec_name="doc24free",
        )
        with patch.object(self.window, "show_message"):
            self.window.populate_apps([first, second])
            self.assertTrue(
                _wait_until(
                    lambda: self.window.selection.get_n_items() == 2
                ),
                "both rows must be present",
            )
            self.window.marked_keys.add("APT::office-suite-2024")
            marked = self.window.marks.get_marked_entries()
            self.assertEqual(
                len(marked), 1, "dedup by key for multi-launcher packages"
            )

    def test_toggling_one_row_marks_the_shared_key(self):
        from appector.models import AppEntry
        first = AppEntry(
            name="Sheet 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/sheet-2024.desktop",
            exec_name="sheet24free",
        )
        second = AppEntry(
            name="Doc 2024",
            manager="APT",
            source="APT / Debian",
            package_id="office-suite-2024",
            details="/usr/share/applications/doc-2024.desktop",
            exec_name="doc24free",
        )
        with patch.object(self.window, "show_message"):
            self.window.populate_apps([first, second])
            self.assertTrue(
                _wait_until(
                    lambda: self.window.selection.get_n_items() == 2
                ),
                "both rows must be present",
            )
            # Simulate toggling the checkbox on the first row.
            self.window.columns.on_check_toggled(
                Mock(get_active=lambda: True), first
            )
            self.assertIn(
                "APT::office-suite-2024", self.window.marked_keys
            )
            # Both rows show as marked (same key).
            for pos in range(self.window.list_store.get_n_items()):
                item = self.window.list_store.get_item(pos)
                self.assertTrue(item.marked, "both rows share the key")
            # Untoggle one row: key removed.
            self.window.columns.on_check_toggled(
                Mock(get_active=lambda: False), second
            )
            self.assertNotIn(
                "APT::office-suite-2024", self.window.marked_keys
            )

    def test_a_failed_folder_ends_the_flow_failed_for_review(self):
        leftover = self._leftover(self.root)
        # A dialog only opens two frame ticks after it maps, and a close
        # before that is silently dropped — no "closed" means the gate
        # would never free. Real windows are always mapped, so show this
        # one like the other windowed tests do.
        self.window.present()
        self.assertTrue(
            _wait_until(lambda: self.window.get_mapped()), "window must map"
        )
        with self._scan_finds([leftover]), self._plan_dialog() as plan_cls, \
                patch.object(
                    maintenance.app_leftovers,
                    "reverify",
                    side_effect=lambda items: (list(items), []),
                ), patch.object(
                    maintenance.app_leftovers,
                    "clean",
                    return_value=(False, 0, 0, "permission denied"),
                ):
            self.controller.on_app_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )
            plan_cls.return_value._on_confirm()

            self.assertTrue(
                _wait_until(
                    lambda: self.window.coordinator.flow is not None
                    and self.window.coordinator.flow.state
                    == FlowState.FAILED
                ),
                "the flow must end failed",
            )
            # The failure dialog stays up for review; closing it is what
            # frees the gate (CONCUR-1). Wait until the dialog has mapped
            # and pumped real frames, so libadwaita has actually opened
            # it and the close is not dropped.
            dialog = self.window.coordinator.dialog
            self.assertTrue(
                _wait_until(lambda: dialog.get_mapped()),
                "the review dialog must map",
            )
            _wait_until(lambda: False, timeout=0.2)  # pump real frames
            dialog.close()
            self.assertTrue(
                _wait_until(lambda: not self.window.coordinator.busy),
                "closing the review dialog must free the gate",
            )

        self.assertTrue(self.root.exists())

    def test_an_empty_selection_can_never_hold_the_gate(self):
        flow = self.window.begin_flow("app leftovers")
        self.assertIsNotNone(flow)
        selection = Mock()
        selection.selected.return_value = []

        # The confirm button is blocked with nothing checked; this is
        # the defensive branch behind that, and it must not deadlock.
        self.controller._start_app_leftover_removal(flow, selection, (), 0)

        self.assertFalse(self.window.coordinator.busy)

    def test_the_window_menu_action_reaches_the_controller(self):
        # The menu item activates win.clean-app-leftovers: without the
        # window's delegating method the action would report "Not
        # available" instead of starting the scan.
        with patch.object(
            self.controller, "on_app_leftovers_clicked"
        ) as handler:
            self.window.on_app_leftovers_clicked()
        handler.assert_called_once_with(None)

    def test_the_settings_controls_reach_the_scan(self):
        settings.update(
            cleanup_keep_paths=["/tmp/appector-kept"],
            cleanup_min_age_hours=24,
        )
        with self._scan_finds([]) as find, patch.object(
            self.window, "show_message"
        ):
            self.controller.on_app_leftovers_clicked()
            self.assertTrue(_wait_until(lambda: find.called), "no scan")

        self.assertEqual(
            find.call_args.kwargs["keep"], ("/tmp/appector-kept",)
        )
        self.assertEqual(find.call_args.kwargs["min_age_hours"], 24)


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SystemLeftoverFlowTests(MainWindowHarness):
    """Roadmap §14 N-9: the root-side scan → picker → plan-bound delete."""

    _PATH = "/var/snap/gone-snap"

    @staticmethod
    def _row(path=None):
        return {
            "path": path or SystemLeftoverFlowTests._PATH,
            "kind": "snap",
            "name": "gone-snap",
            "files": 1,
            "bytes": 16,
        }

    @staticmethod
    def _plan_dialog():
        """The plan is a widget: patch it and read back its calls."""
        return patch.object(maintenance, "ConfirmPlanDialog")

    def test_no_system_leftovers_reports_and_frees_the_gate(self):
        with patch.object(
            maintenance, "list_leftovers_system", return_value=([], [])
        ) as lister, patch.object(self.window, "show_message") as message:
            self.controller.on_system_leftovers_clicked()
            self.assertTrue(_wait_until(lambda: message.called), "no report")

        lister.assert_called_once()
        self.assertEqual(message.call_args.args[0], "No leftover files")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "system-leftover-scan",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_system_leftovers_are_picked_confirmed_and_removed(self):
        with patch.object(
            maintenance,
            "list_leftovers_system",
            return_value=([self._row()], []),
        ), self._plan_dialog() as plan_cls, patch.object(
            maintenance, "clean_leftovers_system"
        ) as clean, patch.object(
            self.window, "show_message"
        ) as message:
            self.controller.on_system_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )

            plan = plan_cls.return_value
            selection = plan_cls.call_args.kwargs["extra_widget"]
            self.assertEqual(selection.__class__.__name__, "LeftoverSelection")
            self.assertEqual(
                [item.path for item in selection.selected()], [self._PATH]
            )

            clean.return_value = SimpleNamespace(
                ok=True, message="Removed 1 folder(s), 1 file(s), 16 B."
            )
            plan._on_confirm()  # consent
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        # The helper gets the confirmed paths plus the plan bound to the
        # amounts the picker showed — never a bare "delete this".
        paths, plan = clean.call_args.args
        self.assertEqual(paths, [self._PATH])
        self.assertEqual(plan.action, "cleanup-leftovers")
        self.assertEqual(plan.package_ids, [self._PATH])
        self.assertEqual(plan.removed_preview, ["files:1", "bytes:16"])
        self.assertEqual(message.call_args.args[0], "Leftover files removed")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "system-leftover-remove",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_a_refused_removal_stays_open_for_review(self):
        with patch.object(
            maintenance,
            "list_leftovers_system",
            return_value=([self._row()], []),
        ), self._plan_dialog() as plan_cls, patch.object(
            maintenance, "TaskProgressDialog"
        ) as progress, patch.object(
            maintenance,
            "clean_leftovers_system",
            return_value=SimpleNamespace(
                ok=False,
                message="Nothing was removed; preview the cleanup again.",
            ),
        ):
            self.controller.on_system_leftovers_clicked()
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )
            plan_cls.return_value._on_confirm()
            self.assertTrue(
                _wait_until(
                    lambda: progress.return_value.finish_failure.called
                ),
                "the failure must reach the dialog",
            )

        failure = progress.return_value.finish_failure.call_args.args[0]
        self.assertIn("preview the cleanup again", failure)
        # The gate stays held while the failure is on screen; only the
        # dialog's own close releases the flow.
        self.assertTrue(self.window.coordinator.busy)
        progress.return_value.connect.call_args.args[1]()
        self.assertFalse(self.window.coordinator.busy)

    def test_a_missing_helper_is_reported_not_raised(self):
        with patch.object(
            maintenance,
            "list_leftovers_system",
            side_effect=maintenance.HelperUnavailable("pkexec is missing"),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_system_leftovers_clicked()
            self.assertTrue(_wait_until(lambda: message.called), "no report")

        self.assertEqual(message.call_args.args[0], "Operation failed")
        self.assertIn("pkexec", message.call_args.args[1])
        self.assertFalse(self.window.coordinator.busy)
        dialog = self.window.coordinator.dialog
        if dialog is not None:
            dialog.close()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SnapRevisionFlowTests(MainWindowHarness):
    """Roadmap §14 N-10: live list → revision IDs first → plan-bound run."""

    _PAIRS = (("core22", "99"),)

    @staticmethod
    def _plan_dialog():
        """The plan is a widget: patch it and read back its calls."""
        return patch.object(maintenance, "ConfirmPlanDialog")

    def test_no_disabled_revisions_reports_and_frees_the_gate(self):
        with patch.object(
            maintenance.snap_revisions,
            "list_disabled",
            return_value=[],
        ) as lister, patch.object(self.window, "show_message") as message:
            self.controller.on_snap_revisions_clicked("core22")
            self.assertTrue(_wait_until(lambda: message.called), "no report")

        lister.assert_called_once()
        self.assertEqual(message.call_args.args[0], "No disabled revisions")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "snap-revision-scan",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_revisions_are_confirmed_and_removed(self):
        listed = [("core22", "99"), ("core22", "101"), ("browser", "7766")]
        with patch.object(
            maintenance.snap_revisions,
            "list_disabled",
            return_value=listed,
        ), self._plan_dialog() as plan_cls, patch.object(
            maintenance, "remove_snap_revisions"
        ) as remove, patch.object(
            self.window, "show_message"
        ) as message:
            self.controller.on_snap_revisions_clicked("core22")
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )

            # The confirmation names only this snap's revisions, each
            # with the size of its payload file.
            plan = plan_cls.return_value
            self.assertIn("2 disabled revision(s) of core22?",
                          plan_cls.call_args.args[1])
            self.assertEqual(
                plan_cls.call_args.kwargs["selected"],
                [
                    f"core22 — revision {revision} "
                    f"({maintenance.cleanup.format_bytes(maintenance.snap_revisions.revision_bytes('core22', revision))})"
                    for revision in ("99", "101")
                ],
            )
            # U2: the consent button waits on the estimate, and these
            # revisions do free their payload size.
            estimate = plan_cls.return_value.set_disk_estimate
            estimate.assert_called_once()
            self.assertIn(
                "Estimated space to be freed", estimate.call_args.args[0]
            )

            remove.return_value = SimpleNamespace(
                ok=True, message="OK core22:99\nOK core22:101"
            )
            plan._on_confirm()  # consent
            self.assertTrue(
                _wait_until(lambda: message.called), "no result shown"
            )

        # The helper gets the confirmed pairs plus the plan bound to
        # exactly what the confirmation listed.
        pairs, plan = remove.call_args.args
        self.assertEqual(pairs, ["core22:99", "core22:101"])
        self.assertEqual(plan.action, "snap-revision")
        self.assertEqual(plan.package_ids, ["core22:99", "core22:101"])
        self.assertEqual(message.call_args.args[0], "Disabled revisions removed")
        self.assertEqual(
            self.async_mock.call_args.kwargs.get("name"),
            "snap-revision-remove",
        )
        self.assertFalse(self.window.coordinator.busy)

    def test_an_unreadable_list_is_reported_not_raised(self):
        with patch.object(
            maintenance.snap_revisions,
            "list_disabled",
            side_effect=OSError("snapd is not running"),
        ), patch.object(self.window, "show_message") as message:
            self.controller.on_snap_revisions_clicked("core22")
            self.assertTrue(_wait_until(lambda: message.called), "no report")

        self.assertEqual(message.call_args.args[0], "Operation failed")
        self.assertIn("snapd is not running", message.call_args.args[1])
        self.assertFalse(self.window.coordinator.busy)
        dialog = self.window.coordinator.dialog
        if dialog is not None:
            dialog.close()

    def test_a_refused_removal_stays_open_for_review(self):
        with patch.object(
            maintenance.snap_revisions,
            "list_disabled",
            return_value=list(self._PAIRS),
        ), self._plan_dialog() as plan_cls, patch.object(
            maintenance, "TaskProgressDialog"
        ) as progress, patch.object(
            maintenance,
            "remove_snap_revisions",
            return_value=SimpleNamespace(
                ok=False,
                message="These revisions are no longer disabled.",
            ),
        ):
            self.controller.on_snap_revisions_clicked("core22")
            self.assertTrue(
                _wait_until(lambda: plan_cls.called), "no plan dialog"
            )
            plan_cls.return_value._on_confirm()
            self.assertTrue(
                _wait_until(
                    lambda: progress.return_value.finish_failure.called
                ),
                "the failure must reach the dialog",
            )

        failure = progress.return_value.finish_failure.call_args.args[0]
        self.assertIn("no longer disabled", failure)
        # The gate stays held while the failure is on screen; only the
        # dialog's own close releases the flow.
        self.assertTrue(self.window.coordinator.busy)
        progress.return_value.connect.call_args.args[1]()
        self.assertFalse(self.window.coordinator.busy)


if __name__ == "__main__":
    unittest.main()
