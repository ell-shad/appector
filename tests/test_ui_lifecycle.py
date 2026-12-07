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

from appector.actions import CANCELLED_MESSAGE, app_key
from appector.models import AppEntry

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.confirm_dialog import ConfirmPlanDialog
    from appector.ui.details_window import DetailsWindow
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


def _descendants(widget):
    """Every child below ``widget``, depth first; GTK4 has no children list."""
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _descendants(child)
        child = child.get_next_sibling()


def _sample_apps():
    """Three removable apps, one per manager the window treats differently."""
    return [
        AppEntry(
            name="Gimp",
            manager="Flatpak",
            source="Flathub",
            package_id="org.gimp.GIMP",
            version="2.10.36",
        ),
        AppEntry(
            name="Firefox",
            manager="Snap",
            source="Snap Store",
            package_id="firefox",
            version="121.0",
        ),
        AppEntry(
            name="Vim",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="vim",
            version="2:9.1.0",
        ),
    ]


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


class _MainWindowHarness:
    """A real MainWindow with scanning and on-disk state isolated per test."""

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

    def _populate(self, apps=None):
        apps = list(apps or _sample_apps())
        self.window.populate_apps(apps)
        self.assertTrue(
            _wait_until(
                lambda: self.window.selection.get_n_items() == len(apps)
            ),
            "the filter model never exposed the populated rows",
        )
        return apps

    def _selected_keys(self):
        return {app_key(item) for item in self.window.get_selected_items()}

    def _marked_file(self):
        path = Path(self.state_home) / "appector" / "marked.json"
        return json.loads(path.read_text(encoding="utf-8"))


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class MainWindowSelectionAndRowTests(_MainWindowHarness, unittest.TestCase):
    """Selection, row activation and marking on the real list model.

    The lifecycle tests stop at "the window is up"; these drive the rows
    themselves: selecting, activating a row, the row checkbox, the action
    bar's Mark/Unmark, and what a rescan does to a selection. The list is
    populated with fixed entries instead of scanning the machine.
    """

    def test_selecting_a_row_updates_the_action_bar(self):
        self._populate()

        self.window.selection.select_item(0, True)

        self.assertTrue(_wait_until(lambda: self.window.selected_count == 1))
        selected = self.window.get_selected_items()
        self.assertEqual(len(selected), 1)
        self.assertEqual(self.window.selection_label.get_label(), "1 selected")
        self.assertTrue(self.window.mark_button.get_sensitive())
        self.assertTrue(self.window.action_revealer.get_reveal_child())
        # Nothing is marked yet, so Unmark stays out of the way.
        self.assertFalse(self.window.unmark_button.get_visible())

    def test_marking_two_selected_rows_marks_and_persists_both(self):
        self._populate()
        self.window.selection.select_item(0, False)
        self.window.selection.select_item(1, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 2))
        keys = self._selected_keys()

        self.window.on_mark_clicked()

        self.assertEqual(self.window.marked_keys, keys)
        self.assertEqual(self._marked_file()["marked"], sorted(keys))
        self.assertEqual(
            self.window.remove_marked_summary.get_label(),
            "2 removable apps marked",
        )
        self.assertTrue(self.window.remove_marked_button.get_sensitive())
        self.assertTrue(self.window.remove_action_revealer.get_reveal_child())
        # Marking rebuilds the rows, so this also checks the rebuild keeps the
        # selection and shows the mark on the new item objects.
        self.assertEqual(self._selected_keys(), keys)
        self.assertTrue(
            all(item.marked for item in self.window.get_selected_items())
        )

    def test_unmarking_selected_rows_clears_the_marks(self):
        self._populate()
        self.window.selection.select_item(0, True)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 1))
        self.window.on_mark_clicked()
        self.assertTrue(self.window.unmark_button.get_visible())

        self.window.on_unmark_clicked()

        self.assertEqual(self.window.marked_keys, set())
        self.assertEqual(self._marked_file()["marked"], [])
        self.assertEqual(
            self.window.remove_marked_summary.get_label(),
            "0 removable apps marked",
        )
        self.assertFalse(self.window.remove_marked_button.get_sensitive())
        self.assertFalse(self.window.remove_action_revealer.get_reveal_child())
        self.assertFalse(self.window.unmark_button.get_visible())

    def test_the_row_checkbox_marks_that_row_only(self):
        self._populate()
        item = self.window.selection.get_item(0)
        check = Gtk.CheckButton()

        check.set_active(True)
        self.window.on_check_toggled(check, item)

        self.assertTrue(item.marked)
        self.assertEqual(item.marked_label, "✓")
        self.assertEqual(self.window.marked_keys, {app_key(item)})
        self.assertEqual(self._marked_file()["marked"], [app_key(item)])

        check.set_active(False)
        self.window.on_check_toggled(check, item)

        self.assertFalse(item.marked)
        self.assertEqual(item.marked_label, "")
        self.assertEqual(self.window.marked_keys, set())

    def test_activating_a_row_opens_details_for_that_row(self):
        self._populate()
        item = self.window.selection.get_item(1)
        opened = []
        real_dialog = DetailsWindow

        def _build(parent, app):
            dialog = real_dialog(parent, app)
            opened.append((dialog, app))
            return dialog

        with patch("appector.window.DetailsWindow", side_effect=_build):
            self.window.on_activate(self.window.column_view, 1)

        self.assertEqual(len(opened), 1, "activating a row opened no details")
        dialog, opened_app = opened[0]
        self.assertEqual(opened_app.package_id, item.package_id)
        self.assertEqual(dialog.get_title(), item.name)
        dialog.force_close()

    def test_a_rescan_keeps_the_selected_rows_selected(self):
        self._populate()
        self.window.selection.select_item(0, True)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 1))
        keys = self._selected_keys()

        # A rescan builds new AppItem objects for the same apps; the selection
        # must follow the apps, not the old objects' positions.
        self._populate(_sample_apps())

        self.assertEqual(self._selected_keys(), keys)
        self.assertTrue(
            _wait_until(
                lambda: self.window.selection_label.get_label() == "1 selected"
            )
        )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class MarkPreviewConfirmExecuteTests(_MainWindowHarness, unittest.TestCase):
    """Mark -> preview -> confirm -> execute -> refresh, end to end.

    The destructive step (`execute_batch_removal`) and the disk-size estimate
    are stubbed; everything else is real: the marked-removal entry point, the
    confirmation dialog the user actually sees, the progress dialog, the
    per-result bookkeeping and the refresh request. Snap and Flatpak entries
    are used so the workflow takes the direct preview path (an APT batch first
    runs the dependency-preview worker, which is a separate mechanism).
    """

    def test_marked_apps_are_previewed_confirmed_removed_and_refreshed(self):
        removable = [
            app for app in _sample_apps() if app.manager != "APT"
        ]
        self._populate(removable)
        self.window.selection.select_item(0, False)
        self.window.selection.select_item(1, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 2))
        self.window.on_mark_clicked()
        self.assertEqual(len(self.window.marked_keys), 2)

        dialogs = []
        plan = {}
        real_confirm = ConfirmPlanDialog

        def _build_confirm(*args, **kwargs):
            plan["title"] = args[1]
            plan.update(kwargs)
            dialog = real_confirm(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        def _close_leftover_dialogs():
            for leftover in dialogs:
                try:
                    leftover.force_close()
                except Exception:
                    pass

        self.addCleanup(_close_leftover_dialogs)

        results = [(app, True, "removed") for app in removable]
        execution = Mock(return_value=(results, "Removed 2 apps."))
        requested = []

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            requested.append(name)
            if name == "scan":
                # The refresh is the assertion; do not scan the machine.
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _inline_estimate(work, on_done=None, on_error=None, **kwargs):
            if on_done is not None:
                on_done(work())

        with (
            patch("appector.window.run_async", side_effect=_inline),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch("appector.window.ConfirmPlanDialog", side_effect=_build_confirm),
            patch(
                "appector.window.get_removal_size_estimate",
                return_value="Estimated space to be freed: about 40 MiB.",
            ),
            patch("appector.window.execute_batch_removal", execution),
            patch.object(self.window, "show_message") as message,
        ):
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(dialogs), 1, "no preview was shown")
            self.assertEqual(plan["title"], "Remove 2 marked apps?")
            self.assertEqual(
                sorted(plan["selected"]),
                ["Firefox (Snap)", "Gimp (Flatpak)"],
            )
            self.assertEqual(plan["confirm_label"], "Remove")
            self.assertTrue(plan["destructive"])
            # No APT cascade here: the preview must not invent one.
            self.assertIsNone(plan["also_removed"])
            self.assertIsNone(plan["files_to_delete"])
            # Every row carries the policy's risk reason.
            self.assertEqual(
                sorted(name for name, _risk, _reason in plan["risk_rows"]),
                ["Firefox", "Gimp"],
            )

            dialog = dialogs[0]
            self.assertEqual(dialog._confirm_button.get_label(), "Remove")
            self.assertTrue(
                dialog._confirm_button.get_sensitive(),
                "an unfinished disk estimate still blocks confirmation",
            )
            self.assertEqual(
                dialog._disk_label.get_label(),
                "Estimated space to be freed: about 40 MiB.",
            )

            dialog._on_confirm_clicked(dialog._confirm_button)

            self.assertEqual(
                execution.call_count, 1, "confirming did not run the plan"
            )
            executed = execution.call_args.args[0]
            self.assertEqual(
                [app.package_id for app in executed],
                [app.package_id for app in removable],
            )
            self.assertFalse(execution.call_args.kwargs.get("purge", False))

            # on_batch_finished runs from the main loop after the worker.
            self.assertTrue(
                _wait_until(lambda: self.window.marked_keys == set()),
                "successful removals were not cleared from the marked set",
            )

            self.assertEqual(self._marked_file()["marked"], [])
            self.assertIsNone(
                self.window.install_progress_dialog,
                "the progress dialog stayed open after success",
            )
            message.assert_called_once()
            self.assertEqual(message.call_args.args[0], "Removal finished")
            # The refresh is requested through the real reload path, and the
            # window shows it is scanning again.
            self.assertEqual(requested[-1], "scan")
            self.assertEqual(requested.count("scan"), 1)
            self.assertFalse(self.window.reload_button.get_sensitive())
            self.assertEqual(
                self.window.window_title.get_subtitle(), "Scanning…"
            )


    def test_a_mixed_result_keeps_failures_marked_and_says_stopped(self):
        # The executor's own wording for an item it cancelled; pinned below so
        # a change to the wire text fails here instead of drifting silently.
        self.assertEqual("Cancelled.", CANCELLED_MESSAGE)

        apps = [
            *_sample_apps()[:2],  # Gimp (Flatpak), Firefox (Snap)
            AppEntry(
                name="Krita",
                manager="Manual",
                source="manual",
                package_id="manual:krita",
                version="5.2.2",
                removal_paths=["/opt/krita"],
            ),
        ]
        by_id = {app.package_id: app for app in apps}
        self._populate(apps)
        for position in range(3):
            self.window.selection.select_item(position, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 3))
        self.window.on_mark_clicked()
        self.assertEqual(len(self.window.marked_keys), 3)

        dialogs = []
        plan = {}
        real_confirm = ConfirmPlanDialog

        def _build_confirm(*args, **kwargs):
            plan["title"] = args[1]
            plan.update(kwargs)
            dialog = real_confirm(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        def _close_leftover_dialogs():
            for leftover in dialogs:
                try:
                    leftover.force_close()
                except Exception:
                    pass

        self.addCleanup(_close_leftover_dialogs)

        results = [
            (by_id["firefox"], True, "Removed snap firefox"),
            (by_id["org.gimp.GIMP"], False, "removal failed: permission denied"),
            (by_id["manual:krita"], False, "Cancelled."),
        ]
        summary = "Stopped: 1 removed, 1 failed, 1 cancelled."
        executed = []

        def _execute(apps_to_remove, progress_callback=None, purge=False,
                     apt_plan=None, cancel=None):
            executed.append(list(apps_to_remove))
            if cancel is not None:
                # What the Cancel button does while the worker is running.
                cancel.set()
            return results, summary

        execution = Mock(side_effect=_execute)
        requested = []

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            requested.append(name)
            if name == "scan":
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _inline_estimate(work, on_done=None, on_error=None, **kwargs):
            if on_done is not None:
                on_done(work())

        with (
            patch("appector.window.run_async", side_effect=_inline),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch("appector.window.ConfirmPlanDialog", side_effect=_build_confirm),
            patch(
                "appector.window.get_removal_size_estimate",
                return_value="Estimated space to be freed: about 60 MiB.",
            ),
            patch("appector.window.execute_batch_removal", execution),
            patch.object(self.window, "show_message") as message,
        ):
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(dialogs), 1, "no preview was shown")
            self.assertEqual(plan["title"], "Remove 3 marked apps?")
            self.assertEqual(len(plan["selected"]), 3)
            # Only the Manual entry has paths to delete, and they are exact.
            self.assertEqual(plan["files_to_delete"], ["/opt/krita"])
            self.assertIsNone(plan["also_removed"])
            self.assertEqual(
                sorted(name for name, _risk, _reason in plan["risk_rows"]),
                ["Firefox", "Gimp", "Krita"],
            )

            dialogs[0]._on_confirm_clicked(dialogs[0]._confirm_button)

            self.assertEqual(execution.call_count, 1)
            self.assertEqual(len(executed[0]), 3)
            self.assertFalse(
                execution.call_args.kwargs.get("purge", False)
            )

            progress = self.window.install_progress_dialog
            self.assertIsNotNone(
                progress, "a stopped batch closed its progress dialog"
            )
            self.assertTrue(_wait_until(lambda: progress._finished))

            # A batch stopped mid-way is "Stopped (partial)", never "Cancelled",
            # and it is not reported as a completed removal.
            self.assertEqual(
                progress._status_label.get_label(), "Stopped (partial)."
            )
            self.assertTrue(progress.get_can_close())
            message.assert_not_called()

            # Only the successful item is unmarked, so the user can retry the
            # other two, and the state file agrees.
            self.assertEqual(
                self.window.marked_keys,
                {app_key(by_id["org.gimp.GIMP"]), app_key(by_id["manual:krita"])},
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted(self.window.marked_keys),
            )

            # Every result and the executor's summary reach the details view.
            report = progress._buffer.get_text(
                progress._buffer.get_start_iter(),
                progress._buffer.get_end_iter(),
                False,
            )
            self.assertIn("[OK] Firefox: Removed snap firefox", report)
            self.assertIn("[FAIL] Gimp: removal failed: permission denied", report)
            self.assertIn("[FAIL] Krita: Cancelled.", report)
            self.assertIn(summary, report)

            self.assertEqual(requested[-1], "scan")
            self.assertFalse(self.window.reload_button.get_sensitive())
            self.assertEqual(
                self.window.window_title.get_subtitle(), "Scanning…"
            )


    def test_an_all_failed_batch_keeps_every_item_marked_and_says_failed(self):
        apps = [
            AppEntry(
                name="Firefox",
                manager="Snap",
                source="Snap Store",
                package_id="firefox",
                version="121.0",
            ),
            AppEntry(
                name="Gimp",
                manager="Flatpak",
                source="Flathub",
                package_id="org.gimp.GIMP",
                version="2.10.36",
            ),
        ]
        by_id = {app.package_id: app for app in apps}
        self._populate(apps)
        self.window.selection.select_item(0, False)
        self.window.selection.select_item(1, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 2))
        self.window.on_mark_clicked()

        dialogs = []
        real_confirm = ConfirmPlanDialog

        def _build_confirm(*args, **kwargs):
            dialog = real_confirm(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        def _close_leftover_dialogs():
            for leftover in dialogs:
                try:
                    leftover.force_close()
                except Exception:
                    pass

        self.addCleanup(_close_leftover_dialogs)

        results = [
            (by_id["firefox"], False, "snapd is not running"),
            (by_id["org.gimp.GIMP"], False, "flatpak exited 1"),
        ]
        summary = "Both removals failed."
        execution = Mock(return_value=(results, summary))
        requested = []

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            requested.append(name)
            if name == "scan":
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _inline_estimate(work, on_done=None, on_error=None, **kwargs):
            if on_done is not None:
                on_done(work())

        with (
            patch("appector.window.run_async", side_effect=_inline),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch("appector.window.ConfirmPlanDialog", side_effect=_build_confirm),
            patch(
                "appector.window.get_removal_size_estimate",
                return_value="Estimated space to be freed: about 30 MiB.",
            ),
            patch("appector.window.execute_batch_removal", execution),
            patch.object(self.window, "show_message") as message,
        ):
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(dialogs), 1, "no preview was shown")
            dialogs[0]._on_confirm_clicked(dialogs[0]._confirm_button)

            self.assertEqual(execution.call_count, 1)
            progress = self.window.install_progress_dialog
            self.assertIsNotNone(
                progress, "a failed batch closed its progress dialog"
            )
            self.assertTrue(_wait_until(lambda: progress._finished))

            # Every item failed without a cancellation: the dialog says
            # "Failed." (not "Stopped" and not "Cancelled"), shows an empty
            # progress bar, and can be closed.
            self.assertEqual(progress._status_label.get_label(), "Failed.")
            self.assertEqual(progress._progress_bar.get_fraction(), 0.0)
            self.assertTrue(progress.get_can_close())
            self.assertFalse(progress._cancel_button.get_visible())
            self.assertTrue(progress._close_button.get_visible())
            message.assert_not_called()

            # Nothing succeeded, so every mark survives for a retry.
            self.assertEqual(
                self.window.marked_keys, {app_key(app) for app in apps}
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted(self.window.marked_keys),
            )

            report = progress._buffer.get_text(
                progress._buffer.get_start_iter(),
                progress._buffer.get_end_iter(),
                False,
            )
            self.assertIn("[FAIL] Firefox: snapd is not running", report)
            self.assertIn("[FAIL] Gimp: flatpak exited 1", report)
            self.assertIn(summary, report)

            # The window still refreshes after a failure.
            self.assertEqual(requested[-1], "scan")
            self.assertFalse(self.window.reload_button.get_sensitive())
            self.assertEqual(
                self.window.window_title.get_subtitle(), "Scanning…"
            )

    def test_apt_batch_shows_the_cascade_and_honours_the_purge_checkbox(self):
        apps = [
            AppEntry(
                name="Vim",
                manager="APT",
                source="Ubuntu 24.04",
                package_id="vim",
                version="2:9.1.0",
            ),
            AppEntry(
                name="Nano",
                manager="APT",
                source="Ubuntu 24.04",
                package_id="nano",
                version="7.2-1",
            ),
        ]
        self._populate(apps)
        self.window.selection.select_item(0, False)
        self.window.selection.select_item(1, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 2))
        self.window.on_mark_clicked()

        cascade = ["vim", "vim-runtime", "xxd"]
        warning = "Removing vim also removes the vim-tiny metapackage."
        apt_preview = {
            "has_apt": True,
            "apt_ok": True,
            "preview": "The following packages will be REMOVED:\n  "
            + " ".join(cascade),
            "blocked": [],
            "blocked_keys": set(),
            "removed_packages": list(cascade),
            "warnings": [warning],
            "plan": {"simulate": "passed"},
        }

        dialogs = []
        plan = {}
        real_confirm = ConfirmPlanDialog

        def _build_confirm(*args, **kwargs):
            plan["title"] = args[1]
            plan.update(kwargs)
            dialog = real_confirm(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        progress_dialogs = []
        real_progress = TaskProgressDialog

        def _build_progress(*args, **kwargs):
            dialog = real_progress(*args, **kwargs)
            progress_dialogs.append(dialog)
            return dialog

        def _close_leftovers():
            for leftover in [*dialogs, *progress_dialogs]:
                try:
                    leftover.force_close()
                except Exception:
                    pass

        self.addCleanup(_close_leftovers)

        prepare = Mock(return_value=apt_preview)
        results = [(app, True, "removed") for app in apps]
        execution = Mock(return_value=(results, "Removed 2 apps."))
        requested = []

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            requested.append(name)
            if name == "scan":
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _inline_estimate(work, on_done=None, on_error=None, **kwargs):
            if on_done is not None:
                on_done(work())

        with (
            patch("appector.window.run_async", side_effect=_inline),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch("appector.window.ConfirmPlanDialog", side_effect=_build_confirm),
            patch("appector.window.TaskProgressDialog", side_effect=_build_progress),
            patch(
                "appector.window.prepare_apt_batch_preview",
                side_effect=prepare,
            ),
            patch(
                "appector.window.get_removal_size_estimate",
                return_value="Estimated space to be freed: about 20 MiB.",
            ),
            patch("appector.window.execute_batch_removal", execution),
            patch.object(self.window, "show_message") as message,
        ):
            self.window.on_remove_marked_clicked()

            # An APT batch first runs the dependency check in the background,
            # so the user sees "Preparing removal" rather than a frozen window.
            preparing = [
                dialog
                for dialog in progress_dialogs
                if dialog.get_title() == "Preparing removal"
            ]
            self.assertEqual(
                len(preparing), 1, "no APT dependency-check dialog"
            )
            self.assertEqual(
                preparing[0]._status_label.get_label(),
                "Checking APT dependencies…",
            )
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(
                [app.package_id for app in prepare.call_args.args[0]],
                ["vim", "nano"],
            )

            self.assertTrue(
                _wait_until(lambda: len(dialogs) == 1),
                "the dependency cascade never reached a preview",
            )
            # The dependency-check dialog is dismissed once the plan exists.
            self.assertIsNone(self.window.progress_dialog)

            self.assertEqual(plan["title"], "Remove 2 marked apps?")
            # The full apt cascade is in the preview, not just the two apps.
            self.assertEqual(plan["also_removed"], cascade)
            self.assertIn(warning, plan["warnings"])
            self.assertFalse(
                any("skipped" in text for text in plan["warnings"]),
                "nothing was skipped, so nothing may claim it was",
            )
            self.assertTrue(
                any("Timeshift" in note for note in plan["notes"]),
                "the APT snapshot reminder is missing",
            )

            checks = [
                widget
                for widget in _descendants(plan["extra_widget"])
                if isinstance(widget, Gtk.CheckButton)
            ]
            self.assertEqual(len(checks), 1)
            self.assertIn(
                "Purge APT configuration files", checks[0].get_label()
            )
            self.assertFalse(
                checks[0].get_active(),
                "purging configuration files must be opt-in",
            )

            checks[0].set_active(True)
            dialogs[0]._on_confirm_clicked(dialogs[0]._confirm_button)

            self.assertTrue(
                execution.call_args.kwargs.get("purge"),
                "the ticked purge checkbox did not reach the executor",
            )
            self.assertEqual(
                execution.call_args.kwargs.get("apt_plan"),
                apt_preview["plan"],
                "the confirmed simulation plan did not reach the executor",
            )

            self.assertTrue(_wait_until(lambda: self.window.marked_keys == set()))
            message.assert_called_once()
            self.assertEqual(message.call_args.args[0], "Removal finished")
            self.assertEqual(requested[-1], "scan")


    def test_blocked_and_unsafe_apt_items_are_dropped_with_a_reason(self):
        # Bash is refused by the safety policy, the second id apt would refuse
        # itself, and Nano is the only item that should survive.
        blocked = AppEntry(
            name="Bash",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="bash",
            version="5.2.21",
        )
        unsafe = AppEntry(
            name="Vim Script",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="vim; rm -rf /",
            version="1.0",
        )
        good = AppEntry(
            name="Nano",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="nano",
            version="7.2-1",
        )
        self._populate([blocked, unsafe, good])
        self.window.selection.select_item(0, False)
        self.window.selection.select_item(1, False)
        self.window.selection.select_item(2, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 3))
        self.window.on_mark_clicked()
        # A policy-blocked package cannot be marked from the UI, but a mark
        # staged before it was blocked survives in marked.json.
        self.window.marked_keys.add(app_key(blocked))
        self.window.save_marked_keys()
        self.assertIn(app_key(blocked), self.window.marked_keys)

        reason = "Unsafe or invalid APT package ID."
        apt_preview = {
            "has_apt": True,
            "apt_ok": True,
            "preview": "The following packages will be REMOVED:\n  nano",
            "blocked": [("Vim Script", reason)],
            "blocked_keys": {app_key(unsafe)},
            "removed_packages": ["nano"],
            "warnings": [],
            "plan": {"simulate": "passed"},
        }

        dialogs = []
        plan = {}
        real_confirm = ConfirmPlanDialog

        def _build_confirm(*args, **kwargs):
            plan["title"] = args[1]
            plan.update(kwargs)
            dialog = real_confirm(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        progress_dialogs = []
        real_progress = TaskProgressDialog

        def _build_progress(*args, **kwargs):
            dialog = real_progress(*args, **kwargs)
            progress_dialogs.append(dialog)
            return dialog

        def _close_leftovers():
            for leftover in [*dialogs, *progress_dialogs]:
                try:
                    leftover.force_close()
                except Exception:
                    pass

        self.addCleanup(_close_leftovers)

        prepare = Mock(return_value=apt_preview)
        results = [(good, True, "removed")]
        execution = Mock(return_value=(results, "Removed 1 app."))
        requested = []

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            requested.append(name)
            if name == "scan":
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _inline_estimate(work, on_done=None, on_error=None, **kwargs):
            if on_done is not None:
                on_done(work())

        with (
            patch("appector.window.run_async", side_effect=_inline),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch("appector.window.ConfirmPlanDialog", side_effect=_build_confirm),
            patch("appector.window.TaskProgressDialog", side_effect=_build_progress),
            patch(
                "appector.window.prepare_apt_batch_preview",
                side_effect=prepare,
            ),
            patch(
                "appector.window.get_removal_size_estimate",
                return_value="Estimated space to be freed: about 8 MiB.",
            ),
            patch("appector.window.execute_batch_removal", execution),
            patch.object(self.window, "show_message"),
        ):
            self.window.on_remove_marked_clicked()

            # The policy-blocked package is filtered before the worker runs;
            # apt's own refusal is what the worker decides.
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(
                [app.package_id for app in prepare.call_args.args[0]],
                ["vim; rm -rf /", "nano"],
            )

            self.assertTrue(
                _wait_until(lambda: len(dialogs) == 1),
                "a partially blocked batch showed no preview",
            )

            # Only the survivor is in the plan; the dropped two are explained
            # in the warnings rather than disappearing silently.
            self.assertEqual(plan["selected"], ["Nano (APT)"])
            self.assertEqual(plan["also_removed"], ["nano"])
            self.assertIn(
                "1 marked item(s) were skipped by the safety policy.",
                plan["warnings"],
            )
            self.assertIn(
                f"Vim Script was dropped from the plan: {reason}",
                plan["warnings"],
            )

            dialogs[0]._on_confirm_clicked(dialogs[0]._confirm_button)

            executed = execution.call_args.args[0]
            self.assertEqual(
                [app.package_id for app in executed],
                ["nano"],
                "the executor received an item the preview dropped",
            )
            self.assertFalse(execution.call_args.kwargs.get("purge", False))

            self.assertTrue(_wait_until(lambda: self.window.marked_keys == {
                app_key(blocked),
                app_key(unsafe),
            }))
            # The dropped items stay staged, so the user can deal with them.
            self.assertEqual(
                self._marked_file()["marked"],
                sorted([app_key(blocked), app_key(unsafe)]),
            )
            self.assertEqual(requested[-1], "scan")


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
