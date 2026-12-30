"""Executed GUI lifecycle tests (TEST-1).

The ``ui-smoke`` tests build each dialog once; these drive the window and the
cancellable progress dialog through the states a user actually reaches:
startup, refresh, a failed scan, search debounce, view switching, close, and
the cancel lifecycle of a running task.

Everything here needs ``gi`` *and* a display, so it skips on headless unit
runs and executes under ``xvfb-run`` in CI. The scan worker is replaced by a
mock: the point is the widget/coordinator state, not scanning the machine.
"""

import contextlib
import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from appector.actions import CANCELLED_MESSAGE, app_key
from appector.flow import InvalidTransition
from appector.models import AppEntry
from appector.plans import Plan

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.confirm_dialog import ConfirmPlanDialog
    from appector.ui.details_window import DetailsWindow
    from appector.ui.progress_dialog import TaskProgressDialog
    from appector.ui.tasks import CancelToken
    from appector.app_item import AppItem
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
            name="GraphicsEditor",
            manager="Flatpak",
            source="Flathub",
            package_id="org.example.GraphicsEditor",
            version="2.10.36",
        ),
        AppEntry(
            name="Browser",
            manager="Snap",
            source="Snap Store",
            package_id="browser",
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
        # A-01 seam 15: the scan flow lives in ScanningController.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", self.run_async
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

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
        # CONCUR-1: a refresh may not start while the startup scan still
        # holds the gate — finish it first, exactly as the real worker
        # would have.
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)

        self.window.on_reload_clicked(self.window.reload_button)

        self.assertEqual(self.run_async.call_count, 2)
        names = [call.kwargs["name"] for call in self.run_async.call_args_list]
        self.assertEqual(names, ["scan", "scan"])
        self.assertFalse(self.window.reload_button.get_sensitive())

    def test_finished_scan_populates_the_window_and_reenables_refresh(self):
        self.window.populate_apps(
            [], [], flow=self.window.coordinator.flow
        )

        self.assertEqual(self.window.window_title.get_subtitle(), "0 apps detected")
        self.assertTrue(self.window.reload_button.get_sensitive())
        self.assertFalse(self.window.scan_spinner.get_visible())
        self.assertFalse(self.window.coordinator.busy)

    def test_failed_scan_stops_the_spinner_and_offers_refresh(self):
        with patch.object(self.window, "show_message") as message:
            self.window._worker_failed("scan", RuntimeError("scanner exploded"))

        self.assertFalse(self.window.scan_spinner.get_visible())
        self.assertTrue(self.window.reload_button.get_sensitive())
        message.assert_called_once()
        self.assertIn("scanner exploded", message.call_args.args[1])

    def test_removal_workflow_lives_in_the_controller(self):
        # A-01 seam 3: the window keeps only a delegate entry point, so
        # the action handler and these tests have one stable call site.
        self.assertIs(self.window.removal.window, self.window)
        with patch.object(
            self.window.removal, "on_remove_marked_clicked"
        ) as handler:
            self.window.on_remove_marked_clicked()

        handler.assert_called_once()

    def test_update_workflow_lives_in_the_controller(self):
        # A-01 seam 4: same contract for updates — the check-updates
        # window action and the residuals signature test call the
        # window, the workflow itself runs in the controller.
        self.assertIs(self.window.updates.window, self.window)
        with patch.object(
            self.window.updates, "on_check_updates_clicked"
        ) as handler:
            self.window.on_check_updates_clicked()

        handler.assert_called_once()

    def test_install_files_workflow_lives_in_the_controller(self):
        # A-01 seam 5: the file-install batch (deb review → install)
        # is controller-owned; the window keeps the entry points the
        # window action, the drop handler and these tests call.
        self.assertIs(self.window.install_files.window, self.window)
        with patch.object(
            self.window.install_files, "start_install_files_batch"
        ) as handler:
            self.window.start_install_files_batch([], [], [])
        handler.assert_called_once()

        with patch.object(
            self.window.install_files, "on_install_clicked"
        ) as handler:
            self.window.on_install_clicked()
        handler.assert_called_once()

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
        # The startup scan holds the gate as a flow, so a close is
        # intercepted (P2/R4 §3.4); finish it first — an idle window must
        # still save state and close.
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)
        self.window.grid_view_button.set_active(True)

        self.assertFalse(self.window.on_close_request())

        state = self._ui_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["view_mode"], "grid")

    # -- the scan banner (F6/U8) ---------------------------------------

    def test_the_scan_banner_can_be_dismissed_until_its_message_changes(self):
        # AdwBanner has no close button of its own, so the window
        # carries a close (x) for it. Dismissing must survive a refresh that
        # recomputes the very same message — on a machine without
        # flatpak/snap that message is permanent, and a banner the user
        # put away has no business returning — while a *different*
        # message is news and shows again.
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)
        banner = self.window.scan_banner
        statuses = [
            ("flatpak", "tool-missing", "flatpak is not installed."),
            ("snap", "tool-missing", "snap is not installed."),
        ]

        self.window.scan_source_status = list(statuses)
        self.window.scanning._update_scan_banner()
        self.assertTrue(banner.get_revealed())

        self.window.scan_banner_dismiss_button.emit("clicked")
        self.assertFalse(banner.get_revealed())
        # The row goes with it — a bare close (x) must not be left behind.
        self.assertFalse(self.window.scan_banner_overlay.get_visible())

        # The same problem set recomputed by a refresh stays away, even
        # though a parallel scan reports its sources in completion
        # order and may attach different messages.
        self.window.scan_source_status = [
            ("snap", "tool-missing", "snap is not installed."),
            ("flatpak", "tool-missing", "flatpak is not installed."),
        ]
        self.window.scanning._update_scan_banner()
        self.assertFalse(banner.get_revealed())
        self.assertFalse(self.window.scan_banner_overlay.get_visible())

        # A changed problem set is a new warning and shows again.
        self.window.scan_source_status = [
            *statuses,
            ("apt", "failed", "apt-get update failed"),
        ]
        self.window.scanning._update_scan_banner()
        self.assertTrue(banner.get_revealed())
        self.assertTrue(self.window.scan_banner_overlay.get_visible())
        self.assertIn("failed: apt", banner.get_title())

        # Once every source is fine the dismissal is forgotten, so a
        # later problem starts from a clean slate.
        self.window.scanning.dismiss_scan_banner()
        self.window.scan_source_status = [
            ("apt", "ok", ""), ("flatpak", "ok", ""), ("snap", "ok", "")
        ]
        self.window.scanning._update_scan_banner()
        self.assertFalse(banner.get_revealed())
        self.assertIsNone(self.window.scanning.scan_banner_dismissed)

    def test_a_dismissed_scan_banner_stays_away_after_a_restart(self):
        # The dismissal travels in ui.json: the same warning must not
        # come back on the next launch of a machine that still lacks the
        # tools.
        self.window.populate_apps([], [], flow=self.window.coordinator.flow)
        self.window.scan_source_status = [
            ("flatpak", "tool-missing", "flatpak is not installed."),
            ("snap", "tool-missing", "snap is not installed."),
        ]
        self.window.scanning._update_scan_banner()
        self.assertTrue(self.window.scan_banner.get_revealed())
        self.window.scan_banner_dismiss_button.emit("clicked")

        self.assertFalse(self.window.on_close_request())
        state = self._ui_state()
        self.assertEqual(
            state["scan_banner_dismissed"],
            [[], ["flatpak", "snap"]],
        )

        window = self._second_window()
        window.scan_source_status = list(self.window.scan_source_status)
        window.scanning._update_scan_banner()

        self.assertFalse(window.scan_banner.get_revealed())
        self.assertFalse(window.scan_banner_overlay.get_visible())

    # -- column layout persistence (§14 N-1) -------------------------

    @staticmethod
    def _destroy_widget(widget):
        try:
            widget.destroy()
        except Exception:
            pass

    def _second_window(self):
        """A fresh window over the same state dir — a restart."""
        window = MainWindow(self.app)
        self.addCleanup(self._destroy_widget, window)
        # Same as setUp: the mocked startup scan never finishes itself.
        window.populate_apps([], [], flow=window.coordinator.flow)
        return window

    def _chooser_checks(self):
        """The header Columns popover's check buttons, keyed by label."""
        checks = {}

        def walk(widget):
            child = widget.get_first_child()
            while child is not None:
                if isinstance(child, Gtk.CheckButton):
                    checks[child.get_label()] = child
                walk(child)
                child = child.get_next_sibling()

        walk(self.window.columns_button.get_popover())
        return checks

    def test_the_arranged_table_survives_a_restart(self):
        columns = self.window.column_widgets
        columns["source"].set_visible(False)
        columns["version"].set_fixed_width(177)
        self.window.column_view.sort_by_column(
            columns["installed"], Gtk.SortType.DESCENDING
        )

        self.window.save_ui_state()

        window = self._second_window()
        again = window.column_widgets

        self.assertFalse(again["source"].get_visible(), "hidden column returned")
        self.assertEqual(again["version"].get_fixed_width(), 177)
        sorter = window.column_view.get_sorter()
        self.assertIs(sorter.get_primary_sort_column(), again["installed"])
        self.assertEqual(
            sorter.get_primary_sort_order(), Gtk.SortType.DESCENDING
        )

    def test_an_unsorted_table_stays_unsorted_after_a_restart(self):
        # column=None is GTK's unsorted state; it must survive as such
        # instead of falling back to the Name default.
        self.window.column_view.sort_by_column(None, Gtk.SortType.ASCENDING)
        self.window.save_ui_state()

        window = self._second_window()

        sorter = window.column_view.get_sorter()
        self.assertIsNone(sorter.get_primary_sort_column())

    def test_a_save_does_not_freeze_content_sized_columns(self):
        # The -1 sentinel: GTK writes fixed-width only when the user
        # drags a divider. Show the window real frames and confirm an
        # untouched column never gains a width, so a restore keeps it
        # sizing to its content.
        self.window.present()
        self.assertTrue(_wait_until(lambda: self.window.get_mapped()))
        _wait_until(lambda: False, timeout=0.2)  # pump real frames

        self.assertEqual(
            self.window.column_widgets["name"].get_fixed_width(), -1
        )
        self.window.save_ui_state()
        self.assertNotIn("width", self._ui_state()["columns"]["name"])

    def test_the_column_chooser_lists_every_hideable_column_and_persists_visibility(self):
        checks = self._chooser_checks()
        titles = {
            column.get_title()
            for column in self.window.column_widgets.values()
        }
        # Marked (the selection) and Name (the row's identity) are
        # structural: hiding either makes the view meaningless, so the
        # chooser never offers them.
        self.assertEqual(set(checks), titles - {"Marked", "Name"})

        checks["Origin"].set_active(False)

        self.assertFalse(self.window.column_widgets["source"].get_visible())
        # The choice is on disk the moment it is made … (column keys
        # are the property names: Origin is "source")
        self.assertFalse(self._ui_state()["columns"]["source"]["visible"])
        # … and a restart comes back the same way.
        self.assertFalse(
            self._second_window().column_widgets["source"].get_visible()
        )

    def test_the_structural_columns_are_offered_nowhere_and_stay_visible(self):
        # A toggle the user must not be able to use is worse than no
        # toggle at all — and a saved layout from an older build that
        # hid Marked or Name is corrected, not honoured.
        checks = self._chooser_checks()
        self.assertNotIn("Marked", checks)
        self.assertNotIn("Name", checks)
        self.assertTrue(self.window.column_widgets["marked"].get_visible())
        self.assertTrue(self.window.column_widgets["name"].get_visible())

        path = Path(self.state_home) / "appector" / "ui.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "columns": {
                        "marked": {"visible": False},
                        "name": {"visible": False},
                    }
                }
            ),
            encoding="utf-8",
        )

        window = self._second_window()
        self.assertTrue(window.column_widgets["marked"].get_visible())
        self.assertTrue(window.column_widgets["name"].get_visible())

    def test_unknown_saved_layout_keys_are_ignored(self):
        # A ui.json from another build, or a hand-edited one: nothing
        # in it may crash the window or reshape the table.
        path = Path(self.state_home) / "appector" / "ui.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "columns": {
                        "gone": {"visible": False, "width": 120},
                        "name": {"width": "wide", "visible": True},
                        "source": {"width": -50, "visible": True},
                        "version": "tall",
                    },
                    "sort": {"column": "gone", "order": "sideways"},
                }
            ),
            encoding="utf-8",
        )

        window = self._second_window()

        self.assertTrue(
            all(
                column.get_visible()
                for column in window.column_widgets.values()
            ),
            "no saved entry may hide or drop a column",
        )
        sorter = window.column_view.get_sorter()
        self.assertIs(
            sorter.get_primary_sort_column(), window.column_widgets["name"]
        )
        self.assertEqual(
            sorter.get_primary_sort_order(), Gtk.SortType.ASCENDING
        )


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
        # A-01 seam 15: the scan flow lives in ScanningController.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", self.run_async
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        # The startup scan never runs under a mocked run_async; finish it
        # so the CONCUR-1 gate is free for the workflow under test.
        self.window.populate_apps(
            [], [], flow=self.window.coordinator.flow
        )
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

        # A-01 seam 16: the activator lives in ColumnsController, so
        # the details builder it reaches is patched on that module.
        with patch(
            "appector.ui.controllers.columns.DetailsWindow", side_effect=_build
        ):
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

    Every case drives the window's own entry points and stubs only what would
    act on the system: `execute_batch_removal`, the APT dependency preview and
    the disk-size estimate. `_removal_workflow` applies those patches and hands
    back what the window built, so each test asserts instead of re-wiring the
    same six patches.
    """

    def _select_and_mark(self, apps):
        self._populate(apps)
        for position in range(len(apps)):
            self.window.selection.select_item(position, False)
        self.assertTrue(
            _wait_until(lambda: self.window.selected_count == len(apps))
        )
        self.window.on_mark_clicked()

    @staticmethod
    def _report(dialog):
        """The details-view text of a progress dialog."""
        buffer_ = dialog._buffer
        return buffer_.get_text(
            buffer_.get_start_iter(), buffer_.get_end_iter(), False
        )

    @staticmethod
    def _close_leftovers(state):
        for dialog in [*state.confirm_dialogs, *state.progress_dialogs]:
            try:
                dialog.force_close()
            except Exception:
                pass

    @contextlib.contextmanager
    def _removal_workflow(
        self,
        execution,
        *,
        prepare=None,
        estimate="Estimated space to be freed: about 40 MiB.",
    ):
        """Patch the system edges and collect what the workflow builds.

        Yields a namespace with the confirm dialogs and their constructor
        arguments (`plans`), every progress dialog, the async request names
        (`requests`) and the patched `message` mock.
        """
        state = SimpleNamespace(
            confirm_dialogs=[],
            plans={},
            progress_dialogs=[],
            requests=[],
            execution=execution,
            prepare=prepare,
            message=None,
        )
        real_confirm = ConfirmPlanDialog
        real_progress = TaskProgressDialog

        def _build_confirm(*args, **kwargs):
            state.plans["title"] = args[1]
            state.plans.update(kwargs)
            dialog = real_confirm(*args, **kwargs)
            state.confirm_dialogs.append(dialog)
            return dialog

        def _build_progress(*args, **kwargs):
            dialog = real_progress(*args, **kwargs)
            state.progress_dialogs.append(dialog)
            return dialog

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            state.requests.append(name)
            if name == "scan":
                # The refresh is asserted, not performed: do not scan this
                # machine. A coordinator-owned *scan* flow still has to
                # end, or CONCUR-1 would hold the gate for the rest of
                # the test — an ungated scan (running behind another
                # operation's report) owns no flow and is left alone.
                coordinator = self.window.coordinator
                if coordinator.kind == "scan":
                    self.window._release_flow(coordinator.flow)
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

        patches = [
            patch(
                "appector.ui.controllers.scanning.run_async",
                side_effect=_inline,
            ),
            patch(
                "appector.ui.controllers.removal.run_async",
                side_effect=_inline,
            ),
            patch("appector.ui.tasks.run_async", side_effect=_inline_estimate),
            patch(
                "appector.ui.controllers.removal.ConfirmPlanDialog",
                side_effect=_build_confirm,
            ),
            patch(
                "appector.ui.controllers.removal.TaskProgressDialog",
                side_effect=_build_progress,
            ),
            patch(
                "appector.ui.controllers.removal.get_removal_size_estimate",
                return_value=estimate,
            ),
            patch(
                "appector.ui.controllers.removal.execute_batch_removal",
                execution,
            ),
        ]
        if prepare is not None:
            patches.append(
                patch(
                    "appector.ui.controllers.removal.prepare_apt_batch_preview",
                    side_effect=prepare,
                )
            )

        with contextlib.ExitStack() as stack:
            for active in patches:
                stack.enter_context(active)
            state.message = stack.enter_context(
                patch.object(self.window, "show_message")
            )
            self.addCleanup(self._close_leftovers, state)
            yield state

    # -- cases --------------------------------------------------------------

    def test_marked_apps_are_previewed_confirmed_removed_and_refreshed(self):
        removable = [app for app in _sample_apps() if app.manager != "APT"]
        self._select_and_mark(removable)
        self.assertEqual(len(self.window.marked_keys), 2)

        results = [(app, True, "removed") for app in removable]
        execution = Mock(return_value=(results, "Removed 2 apps."))

        with self._removal_workflow(execution) as flow:
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(flow.confirm_dialogs), 1, "no preview")
            self.assertEqual(flow.plans["title"], "Remove 2 marked apps?")
            self.assertEqual(
                sorted(flow.plans["selected"]),
                ["Browser (Snap)", "GraphicsEditor (Flatpak)"],
            )
            self.assertEqual(flow.plans["confirm_label"], "Remove")
            self.assertTrue(flow.plans["destructive"])
            self.assertIsNone(flow.plans["also_removed"])
            self.assertIsNone(flow.plans["files_to_delete"])
            self.assertEqual(
                sorted(
                    name for name, _risk, _reason in flow.plans["risk_rows"]
                ),
                ["Browser", "GraphicsEditor"],
            )

            dialog = flow.confirm_dialogs[0]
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
            self.assertEqual(
                [app.package_id for app in execution.call_args.args[0]],
                [app.package_id for app in removable],
            )
            self.assertFalse(execution.call_args.kwargs.get("purge", False))

            self.assertTrue(
                _wait_until(lambda: self.window.marked_keys == set()),
                "successful removals were not cleared from the marked set",
            )
            self.assertEqual(self._marked_file()["marked"], [])
            self.assertIsNone(
                self.window.coordinator.dialog,
                "a successful removal left its flow attached",
            )
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Removal finished")
            self.assertEqual(flow.requests[-1], "scan")
            self.assertEqual(flow.requests.count("scan"), 1)
            self.assertFalse(self.window.reload_button.get_sensitive())
            self.assertEqual(
                self.window.window_title.get_subtitle(), "Scanning…"
            )

    def test_the_batch_dialog_streams_the_privileged_run_live(self):
        removable = [app for app in _sample_apps() if app.manager != "APT"]
        self._select_and_mark(removable)
        # One failure keeps the dialog open after the run, so the stream
        # the worker captured can still be replayed at its real widgets.
        results = [
            (removable[0], True, "removed"),
            (removable[1], False, "boom"),
        ]
        execution = Mock(return_value=(results, "Stopped: 1 removed, 1 failed."))

        with self._removal_workflow(execution) as flow:
            self.window.on_remove_marked_clicked()
            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertEqual(execution.call_count, 1)
            streamed = execution.call_args.kwargs.get("output_callback")
            self.assertIsNotNone(
                streamed, "the batch worker passed no live output feed"
            )

            progress = flow.progress_dialogs[-1]
            streamed("Removing demo-pkg (1.0)…")
            self.assertTrue(
                _wait_until(
                    lambda: progress._status_label.get_label()
                    == "Removing demo-pkg (1.0)…"
                ),
                "the streamed run never reached the status label",
            )
            progress.flush_output()
            text = progress._buffer.get_text(
                progress._buffer.get_start_iter(),
                progress._buffer.get_end_iter(),
                True,
            )
            self.assertIn("Removing demo-pkg (1.0)…", text)

    def test_a_mixed_result_keeps_failures_marked_and_says_stopped(self):
        self.assertEqual("Cancelled.", CANCELLED_MESSAGE)

        apps = [
            *_sample_apps()[:2],  # GraphicsEditor (Flatpak), Browser (Snap)
            AppEntry(
                name="Sketcher",
                manager="Manual",
                source="manual",
                package_id="manual:sketcher",
                version="5.2.2",
                removal_paths=["/opt/sketcher"],
            ),
        ]
        by_id = {app.package_id: app for app in apps}
        self._select_and_mark(apps)
        self.assertEqual(len(self.window.marked_keys), 3)

        results = [
            (by_id["browser"], True, "Removed snap browser"),
            (by_id["org.example.GraphicsEditor"], False, "removal failed: permission denied"),
            (by_id["manual:sketcher"], False, "Cancelled."),
        ]
        summary = "Stopped: 1 removed, 1 failed, 1 cancelled."

        def _execute(apps_to_remove, progress_callback=None, purge=False,
                     apt_plan=None, cancel=None, output_callback=None):
            if cancel is not None:
                # What the Cancel button does while the worker is running.
                cancel.set()
            return results, summary

        execution = Mock(side_effect=_execute)

        with self._removal_workflow(execution) as flow:
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(flow.confirm_dialogs), 1, "no preview")
            self.assertEqual(flow.plans["title"], "Remove 3 marked apps?")
            self.assertEqual(len(flow.plans["selected"]), 3)
            self.assertEqual(flow.plans["files_to_delete"], ["/opt/sketcher"])
            self.assertIsNone(flow.plans["also_removed"])
            self.assertEqual(
                sorted(
                    name for name, _risk, _reason in flow.plans["risk_rows"]
                ),
                ["Browser", "GraphicsEditor", "Sketcher"],
            )

            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertEqual(execution.call_count, 1)
            self.assertEqual(len(execution.call_args.args[0]), 3)
            self.assertFalse(execution.call_args.kwargs.get("purge", False))

            progress = self.window.coordinator.dialog
            self.assertIsNotNone(
                progress, "a stopped batch closed its progress dialog"
            )
            self.assertTrue(_wait_until(lambda: progress._finished))

            self.assertEqual(
                progress._status_label.get_label(), "Stopped (partial)."
            )
            self.assertTrue(progress.get_can_close())
            flow.message.assert_not_called()

            self.assertEqual(
                self.window.marked_keys,
                {
                    app_key(by_id["org.example.GraphicsEditor"]),
                    app_key(by_id["manual:sketcher"]),
                },
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted(self.window.marked_keys),
            )

            report = self._report(progress)
            self.assertIn("[OK] Browser: Removed snap browser", report)
            self.assertIn("[FAIL] GraphicsEditor: removal failed: permission denied", report)
            self.assertIn("[FAIL] Sketcher: Cancelled.", report)
            self.assertIn(summary, report)

            self.assertEqual(flow.requests[-1], "scan")
            self.assertFalse(self.window.reload_button.get_sensitive())
            self.assertEqual(
                self.window.window_title.get_subtitle(), "Scanning…"
            )

    def test_an_all_failed_batch_keeps_every_item_marked_and_says_failed(self):
        apps = [
            AppEntry(
                name="Browser",
                manager="Snap",
                source="Snap Store",
                package_id="browser",
                version="121.0",
            ),
            AppEntry(
                name="GraphicsEditor",
                manager="Flatpak",
                source="Flathub",
                package_id="org.example.GraphicsEditor",
                version="2.10.36",
            ),
        ]
        by_id = {app.package_id: app for app in apps}
        self._select_and_mark(apps)

        results = [
            (by_id["browser"], False, "snapd is not running"),
            (by_id["org.example.GraphicsEditor"], False, "flatpak exited 1"),
        ]
        summary = "Both removals failed."
        execution = Mock(return_value=(results, summary))

        with self._removal_workflow(execution) as flow:
            self.window.on_remove_marked_clicked()

            self.assertEqual(len(flow.confirm_dialogs), 1, "no preview")
            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertEqual(execution.call_count, 1)
            progress = self.window.coordinator.dialog
            self.assertIsNotNone(
                progress, "a failed batch closed its progress dialog"
            )
            self.assertTrue(_wait_until(lambda: progress._finished))

            self.assertEqual(progress._status_label.get_label(), "Failed.")
            self.assertEqual(progress._progress_bar.get_fraction(), 0.0)
            self.assertTrue(progress.get_can_close())
            self.assertFalse(progress._cancel_button.get_visible())
            self.assertTrue(progress._close_button.get_visible())
            flow.message.assert_not_called()

            self.assertEqual(
                self.window.marked_keys, {app_key(app) for app in apps}
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted(self.window.marked_keys),
            )

            report = self._report(progress)
            self.assertIn("[FAIL] Browser: snapd is not running", report)
            self.assertIn("[FAIL] GraphicsEditor: flatpak exited 1", report)
            self.assertIn(summary, report)

            self.assertEqual(flow.requests[-1], "scan")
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
        self._select_and_mark(apps)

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
            "plan": Plan(
                action="batch-remove",
                package_ids=["vim", "nano"],
                removed_preview=list(cascade),
            ),
        }
        original_plan_hash = apt_preview["plan"].plan_hash
        prepare = Mock(return_value=apt_preview)
        results = [(app, True, "removed") for app in apps]
        execution = Mock(return_value=(results, "Removed 2 apps."))

        with self._removal_workflow(execution, prepare=prepare) as flow:
            self.window.on_remove_marked_clicked()

            preparing = [
                dialog
                for dialog in flow.progress_dialogs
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
                _wait_until(lambda: len(flow.confirm_dialogs) == 1),
                "the dependency cascade never reached a preview",
            )
            prepare = self.window.coordinator.dialog
            self.assertIsNotNone(prepare)
            self.assertTrue(
                prepare.finished,
                "the dependency-check dialog was not dismissed",
            )

            self.assertEqual(flow.plans["title"], "Remove 2 marked apps?")
            self.assertEqual(flow.plans["also_removed"], cascade)
            self.assertIn(warning, flow.plans["warnings"])
            self.assertFalse(
                any("skipped" in text for text in flow.plans["warnings"]),
                "nothing was skipped, so nothing may claim it was",
            )
            self.assertTrue(
                any("Timeshift" in note for note in flow.plans["notes"]),
                "the APT snapshot reminder is missing",
            )

            checks = [
                widget
                for widget in _descendants(flow.plans["extra_widget"])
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
            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertTrue(
                execution.call_args.kwargs.get("purge"),
                "the ticked purge checkbox did not reach the executor",
            )
            self.assertEqual(
                execution.call_args.kwargs.get("apt_plan"),
                apt_preview["plan"],
                "the confirmed simulation plan did not reach the executor",
            )
            apt_plan = execution.call_args.kwargs.get("apt_plan")
            self.assertEqual(
                apt_plan.action,
                "batch-purge",
                "confirming with purge ticked must re-bind the plan to "
                "the operation the user consented to",
            )
            self.assertNotEqual(
                apt_plan.plan_hash,
                original_plan_hash,
                "the re-bound operation must travel in a fresh plan hash",
            )
            self.assertEqual(apt_plan.plan_hash, apt_plan.compute_hash())

            self.assertTrue(_wait_until(lambda: self.window.marked_keys == set()))
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Removal finished")
            self.assertEqual(flow.requests[-1], "scan")

    def test_an_over_cap_batch_is_confirmed_only_by_name(self):
        apps = [
            AppEntry(
                name="Vim",
                manager="APT",
                source="Ubuntu 24.04",
                package_id="vim",
                version="2:9.1.0",
            )
        ]
        self._select_and_mark(apps)

        removed = ["vim"] + [f"pkg{index}" for index in range(100)]
        plan = Plan(
            action="batch-remove",
            package_ids=["vim"],
            removed_preview=list(removed),
        )
        apt_preview = {
            "has_apt": True,
            "apt_ok": True,
            "preview": "The following packages will be REMOVED:\n  "
            + " ".join(removed),
            "blocked": [],
            "blocked_keys": set(),
            "removed_packages": list(removed),
            "warnings": [
                "Over the safety limit: 101 packages would be removed; "
                "the safety limit is 100."
            ],
            "over_cap": True,
            "plan": plan,
        }
        prepare = Mock(return_value=apt_preview)
        results = [(app, True, "removed") for app in apps]
        execution = Mock(return_value=(results, "Removed 1 app."))

        with self._removal_workflow(execution, prepare=prepare) as flow:
            self.window.on_remove_marked_clicked()

            self.assertTrue(
                _wait_until(lambda: len(flow.confirm_dialogs) == 1),
                "the over-cap preview never reached a confirm dialog",
            )
            self.assertEqual(flow.plans["confirm_label"], "Remove anyway")
            self.assertIn("safety limit", flow.plans["warnings"][0])
            self.assertFalse(
                plan.cap_override,
                "the preview must not bind the consent itself",
            )

            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertTrue(
                plan.cap_override,
                "the destructive press never bound the consent",
            )
            self.assertEqual(
                execution.call_args.kwargs.get("apt_plan"), plan
            )
            self.assertTrue(_wait_until(lambda: self.window.marked_keys == set()))
            flow.message.assert_called_once()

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
        self._select_and_mark([blocked, unsafe, good])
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
        prepare = Mock(return_value=apt_preview)
        execution = Mock(return_value=([(good, True, "removed")], "Removed 1 app."))

        with self._removal_workflow(execution, prepare=prepare) as flow:
            self.window.on_remove_marked_clicked()

            # The policy-blocked package is filtered before the worker runs;
            # apt's own refusal is what the worker decides.
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(
                [app.package_id for app in prepare.call_args.args[0]],
                ["vim; rm -rf /", "nano"],
            )

            self.assertTrue(
                _wait_until(lambda: len(flow.confirm_dialogs) == 1),
                "a partially blocked batch showed no preview",
            )

            self.assertEqual(flow.plans["selected"], ["Nano (APT)"])
            self.assertEqual(flow.plans["also_removed"], ["nano"])
            self.assertIn(
                "1 marked item(s) were skipped by the safety policy.",
                flow.plans["warnings"],
            )
            self.assertIn(
                f"Vim Script was dropped from the plan: {reason}",
                flow.plans["warnings"],
            )

            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertEqual(
                [app.package_id for app in execution.call_args.args[0]],
                ["nano"],
                "the executor received an item the preview dropped",
            )
            self.assertFalse(execution.call_args.kwargs.get("purge", False))

            self.assertTrue(
                _wait_until(
                    lambda: self.window.marked_keys
                    == {app_key(blocked), app_key(unsafe)}
                )
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted([app_key(blocked), app_key(unsafe)]),
            )
            self.assertEqual(flow.requests[-1], "scan")

    def test_an_all_blocked_apt_batch_shows_the_blocked_message(self):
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
        self._select_and_mark(apps)

        reason = "Simulation would remove critical packages."
        apt_preview = {
            "has_apt": True,
            "apt_ok": False,
            "preview": (
                "Blocked by safety policy.\n\n"
                "APT simulation says the following critical packages would be "
                "removed:\n\n  libc6"
            ),
            "blocked": [("Vim", reason), ("Nano", reason)],
            "blocked_keys": {app_key(app) for app in apps},
            "removed_packages": [],
            "warnings": [],
            "plan": None,
        }
        prepare = Mock(return_value=apt_preview)
        execution = Mock()

        with self._removal_workflow(execution, prepare=prepare) as flow:
            self.window.on_remove_marked_clicked()

            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(
                [app.package_id for app in prepare.call_args.args[0]],
                ["vim", "nano"],
            )

            self.assertTrue(
                _wait_until(lambda: flow.message.called),
                "an all-blocked batch said nothing",
            )
            # Nothing is offered for confirmation, nothing runs, and the
            # dependency-check dialog is dismissed first.
            self.assertEqual(
                flow.confirm_dialogs, [], "an all-blocked batch offered a plan"
            )
            self.assertIsNone(
                self.window.coordinator.dialog,
                "an all-blocked batch still holds the operation gate",
            )
            execution.assert_not_called()

            flow.message.assert_called_once()
            title, body = flow.message.call_args.args[:2]
            self.assertEqual(title, "APT batch removal blocked")
            self.assertIn("Blocked by safety policy.", body)
            self.assertIn("Blocked/skipped APT apps:", body)
            self.assertIn(f"• Vim: {reason}", body)
            self.assertIn(f"• Nano: {reason}", body)

            # The batch never reached execution, so nothing was cleared and no
            # refresh was requested. The marks stay put for the user.
            self.assertNotIn("scan", flow.requests)
            self.assertEqual(
                self.window.marked_keys, {app_key(app) for app in apps}
            )
            self.assertEqual(
                self._marked_file()["marked"],
                sorted(app_key(app) for app in apps),
            )


    def test_a_dropped_apt_item_does_not_take_a_surviving_snap_item_with_it(self):
        vim = AppEntry(
            name="Vim",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="vim",
            version="2:9.1.0",
        )
        browser = AppEntry(
            name="Browser",
            manager="Snap",
            source="Snap Store",
            package_id="browser",
            version="121.0",
        )
        self._select_and_mark([vim, browser])

        reason = "Simulation would remove critical packages."
        apt_preview = {
            "has_apt": True,
            "apt_ok": False,
            "preview": "Blocked by safety policy.",
            "blocked": [("Vim", reason)],
            "blocked_keys": {app_key(vim)},
            "removed_packages": [],
            "warnings": [],
            "plan": None,
        }
        prepare = Mock(return_value=apt_preview)
        execution = Mock(return_value=([(browser, True, "removed")], "Removed 1 app."))

        with self._removal_workflow(execution, prepare=prepare) as flow:
            self.window.on_remove_marked_clicked()

            # The window hands the whole batch to the dependency check; the
            # preview keeps only the APT apps (pinned in test_apt_preview).
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(
                [app.package_id for app in prepare.call_args.args[0]],
                ["vim", "browser"],
            )

            self.assertTrue(
                _wait_until(lambda: len(flow.confirm_dialogs) == 1),
                "dropping the APT item also dropped the Snap one",
            )
            self.assertEqual(flow.plans["selected"], ["Browser (Snap)"])
            self.assertIsNone(
                flow.plans["also_removed"],
                "a blocked APT batch must not contribute a cascade",
            )
            self.assertIn(
                f"Vim was dropped from the plan: {reason}",
                flow.plans["warnings"],
            )
            self.assertFalse(
                any("skipped" in text for text in flow.plans["warnings"]),
                "a policy-blocked batch is not the same as a skipped mark",
            )

            flow.confirm_dialogs[0]._on_confirm_clicked(
                flow.confirm_dialogs[0]._confirm_button
            )

            self.assertEqual(
                [app.package_id for app in execution.call_args.args[0]],
                ["browser"],
            )
            self.assertTrue(
                _wait_until(lambda: self.window.marked_keys == {app_key(vim)})
            )
            self.assertEqual(self._marked_file()["marked"], [app_key(vim)])
            self.assertEqual(flow.requests[-1], "scan")

    def test_the_batch_finish_runs_the_shared_auto_clean_policy(self):
        # §13.6/§13.11 + N-3: both removal completion paths call the
        # one app_leftovers.auto_clean_after policy. The batch path runs
        # it on the worker thread (batch_worker) and hands the formatted
        # lines to the completion handler, which only reports them into
        # the still-open result dialog — a huge leftover tree must not
        # pause the UI.
        from appector.ui.controllers import removal as removal_module

        apps = self._populate()
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)
        dialog = Mock()
        results = [(apps[0], True, "Removed"), (apps[1], False, "FAIL")]

        with patch(
            "appector.ui.controllers.removal.execute_batch_removal",
            return_value=(results, "done"),
        ), patch(
            "appector.ui.controllers.removal.app_leftovers.auto_clean_after",
            return_value=(2, 3, 120, ["note"]),
        ) as policy, patch(
            "appector.ui.controllers.removal.post_removal_report"
            ".save_for_batch",
            return_value=None,
        ), patch.object(
            # Marshal inline: the test drives the worker without a
            # GLib loop of its own.
            removal_module.GLib,
            "idle_add",
            side_effect=lambda function, *args: function(*args),
        ):
            self.window.removal.batch_worker(flow, dialog, apps)

        # Only successful removals reach the policy.
        policy.assert_called_once_with(apps[0].manager, apps[0].package_id)
        outputs = [
            call.args[0] for call in dialog.append_output.call_args_list
        ]
        self.assertIn(
            "Leftovers removed: 2 folder(s), 3 file(s), 120 bytes", outputs
        )
        self.assertIn("  note", outputs)
        # One row failed, so the batch reports failure, not success.
        dialog.finish_failure.assert_called_once()

    def test_the_batch_worker_saves_the_report_and_points_at_it(self):
        # N-8: the report is gathered and written on the worker thread
        # (registry checks and dpkg queries are subprocesses); the
        # completion handler only receives the path and points at it —
        # here in the dialog, which stays open for a partial run.
        from appector.ui.controllers import removal as removal_module

        apps = self._populate()
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)
        dialog = Mock()
        results = [(apps[0], True, "Removed"), (apps[1], False, "FAIL")]

        with patch(
            "appector.ui.controllers.removal.execute_batch_removal",
            return_value=(results, "done"),
        ), patch(
            "appector.ui.controllers.removal.app_leftovers.auto_clean_after",
            return_value=None,
        ), patch(
            "appector.ui.controllers.removal.post_removal_report"
            ".save_for_batch",
            return_value=Path("/tmp/opencode/report.txt"),
        ) as save, patch.object(
            removal_module.GLib,
            "idle_add",
            side_effect=lambda function, *args: function(*args),
        ):
            self.window.removal.batch_worker(flow, dialog, apps)

        # The keep list from Settings is what the report honours.
        self.assertIsInstance(save.call_args.kwargs["keep"], tuple)
        outputs = [
            call.args[0] for call in dialog.append_output.call_args_list
        ]
        self.assertIn("Post-removal report: /tmp/opencode/report.txt", outputs)
        dialog.finish_failure.assert_called_once()

    def test_a_report_that_cannot_be_written_never_fails_the_batch(self):
        # The removal already happened: a full disk or a locked state
        # dir must cost a log line, not a failed batch (N-8).
        from appector.ui.controllers import removal as removal_module

        apps = self._populate()
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)
        dialog = Mock()
        results = [(apps[0], True, "Removed")]

        with patch(
            "appector.ui.controllers.removal.execute_batch_removal",
            return_value=(results, "done"),
        ), patch(
            "appector.ui.controllers.removal.app_leftovers.auto_clean_after",
            return_value=None,
        ), patch(
            "appector.ui.controllers.removal.post_removal_report"
            ".save_for_batch",
            side_effect=OSError("state dir is read-only"),
        ), patch(
            "appector.ui.controllers.removal._log_action"
        ) as log_action, patch.object(
            removal_module.GLib,
            "idle_add",
            side_effect=lambda function, *args: function(*args),
        ), patch.object(
            self.window, "show_message"
        ):
            # No exception reaches run_async: the batch still completes.
            self.window.removal.batch_worker(flow, dialog, apps)

        self.assertTrue(
            any(
                "REMOVAL_REPORT_FAILED" in call.args[0]
                for call in log_action.call_args_list
            )
        )
        # The completion handler got None instead of a path.
        outputs = [
            call.args[0] for call in dialog.append_output.call_args_list
        ]
        self.assertFalse(
            any("Post-removal report" in line for line in outputs)
        )
        dialog.finish_success.assert_called_once()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class DetailsAutoCleanTests(unittest.TestCase):
    """N-3: the details window's auto-clean pass runs off the main loop.

    ``on_removal_finished`` used to scan the disk synchronously for the
    removed package's folders before it could reload and close. The
    pass now belongs to ``run_async``; only its outcome formats the
    second result and finishes the card — and a failed pass must still
    finish it.
    """

    def setUp(self):
        if not GTK_AVAILABLE:
            self.skipTest("GTK 4 + a display are not available")
        from appector.ui.details_window import DetailsWindow

        self.parent = Gtk.Window()
        self.addCleanup(self.parent.destroy)
        app = SimpleNamespace(
            name="Hero", manager="APT", version="1.0", source="apt",
            package_id="hero", installed_at="", category="Apps", details="",
        )
        self.dialog = DetailsWindow(self.parent, app)
        self.addCleanup(self.dialog.force_close)

    def test_the_clean_pass_is_scheduled_not_run_inline(self):
        cleaned = (2, 3, 120, ["note"])
        with patch.object(self.dialog, "show_result") as show_result, \
                patch.object(self.dialog, "close") as close, \
                patch("appector.ui.details_window.run_async") as run_async:
            self.dialog.on_removal_finished(None, True, "Hero removed.")

            # Nothing touched the disk: the task was handed to a worker.
            run_async.assert_called_once()
            self.assertEqual(run_async.call_args.kwargs.get("name"), "auto-clean")
            task = run_async.call_args.args[0]
            with patch(
                "appector.ui.details_window.app_leftovers.auto_clean_after",
                return_value=cleaned,
            ) as policy:
                self.assertEqual(task(), cleaned)
            policy.assert_called_once_with("APT", "hero")
            # The base result showed immediately; the card stays open
            # until the pass reports back.
            show_result.assert_called_once_with(True, "Hero removed.")
            close.assert_not_called()

            run_async.call_args.kwargs["on_done"](cleaned)

        summary = show_result.call_args.args[1]
        self.assertIn("Leftovers removed: 2 folder(s), 3 file(s), 120 bytes", summary)
        self.assertIn("  note", summary)
        close.assert_called_once()

    def test_a_failed_pass_still_finishes_the_card(self):
        with patch.object(self.dialog, "show_result") as show_result, \
                patch.object(self.dialog, "close") as close, \
                patch("appector.ui.details_window.run_async") as run_async:
            self.dialog.on_removal_finished(None, True, "Hero removed.")

            run_async.call_args.kwargs["on_error"](RuntimeError("boom"))

        # No leftovers line, but the window must not stay open over a
        # finished removal.
        show_result.assert_called_once_with(True, "Hero removed.")
        close.assert_called_once()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class DetailsOverCapConsentTests(unittest.TestCase):
    """The over-cap single removal is confirmed by name, then bound.

    The plan stays clean through the preview; only the destructive
    "Remove anyway" press calls ``allow_over_cap``, folding the consent
    into the plan hash before the execution worker — and then the root
    side — ever sees the plan.
    """

    def setUp(self):
        if not GTK_AVAILABLE:
            self.skipTest("GTK 4 + a display are not available")
        from appector.ui.details_window import DetailsWindow

        self.parent = Gtk.Window()
        self.addCleanup(self.parent.destroy)
        app = SimpleNamespace(
            name="Hero", manager="APT", version="1.0", source="apt",
            package_id="hero", installed_at="", category="Apps", details="",
        )
        self.dialog = DetailsWindow(self.parent, app)
        self.addCleanup(self.dialog.force_close)

    def test_an_over_cap_cascade_confirms_with_remove_anyway(self):
        import appector.ui.details_window as details_module

        removed = ["hero"] + [f"pkg{index}" for index in range(100)]
        plan = Plan(
            action="remove",
            package_ids=["hero"],
            removed_preview=list(removed),
        )
        message = (
            "APT simulation preview:\n\n"
            "The following packages will be removed:\n\n"
            + "\n".join(f"• {entry}" for entry in removed)
        )
        warnings = (
            "Over the safety limit: 101 packages would be removed; the "
            "safety limit is 100. Review the full list and confirm to "
            "proceed anyway."
        )

        with patch.object(details_module, "ConfirmPlanDialog") as dialog_cls, \
                patch.object(details_module, "run_async") as run_async:
            dialog_cls.return_value._on_confirm = None
            self.dialog.on_apt_simulation_finished(
                None, True, message, plan, warnings
            )

            kwargs = dialog_cls.call_args.kwargs
            self.assertEqual(kwargs["confirm_label"], "Remove anyway")
            self.assertIn("safety limit", kwargs["warnings"][0])
            self.assertFalse(plan.cap_override)

            # The destructive press is the consent: it binds before the
            # execution worker is scheduled.
            dialog_cls.return_value._on_confirm()
            self.assertTrue(plan.cap_override)
            run_async.assert_called_once()
            self.assertEqual(
                run_async.call_args.kwargs.get("name"),
                "details-apt-removal",
            )

            # U2: this dialog's consent button waits on the disk
            # estimate like every other plan dialog's — the APT path
            # must fill it too, from the simulation's removed set.
            estimate = dialog_cls.return_value.set_disk_estimate_async
            estimate.assert_called_once()
            with patch.object(
                details_module,
                "get_removal_size_estimate",
                return_value="Estimated space to be freed: 1 MiB",
            ) as measure:
                estimate.call_args.args[0]()
            measure.assert_called_once_with(
                [self.dialog.app], apt_package_ids=list(removed)
            )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class DetailsRemoveButtonTests(unittest.TestCase):
    """The details card's Remove button must actually start a removal.

    ``on_remove_clicked`` used to set ``_removal_in_progress`` around
    the dispatch, which tripped ``start_removal``'s own guard on its
    first line: every click — from any details window, Storage Health's
    included — returned without reaching a flow.
    """

    def setUp(self):
        if not GTK_AVAILABLE:
            self.skipTest("GTK 4 + a display are not available")
        from appector.ui.details_window import DetailsWindow

        self.parent = Gtk.Window()
        self.addCleanup(self.parent.destroy)
        app = SimpleNamespace(
            name="Hero", manager="APT", version="1.0", source="apt",
            package_id="hero", installed_at="", category="Apps", details="",
        )
        self.dialog = DetailsWindow(self.parent, app)
        self.addCleanup(self.dialog.force_close)

    def test_clicking_remove_starts_the_apt_preview(self):
        with patch("appector.ui.details_window.run_async") as run_async:
            self.assertIsNotNone(self.dialog.remove_button)

            self.dialog.remove_button.emit("clicked")

            # The APT branch took the flag and scheduled the preview —
            # the click reached the flow instead of dying on the guard.
            self.assertTrue(self.dialog._removal_in_progress)
            self.assertFalse(self.dialog.remove_button.get_sensitive())
            run_async.assert_called_once()
            self.assertEqual(
                run_async.call_args.kwargs.get("name"),
                "details-apt-preview",
            )

            # The flag now belongs to the flow: a second click while the
            # preview runs must not schedule a second worker.
            self.dialog.remove_button.emit("clicked")
            run_async.assert_called_once()

    def test_the_button_reaches_the_non_apt_flow_too(self):
        from appector.ui.details_window import DetailsWindow

        app = SimpleNamespace(
            name="Snapful", manager="Snap", version="1.0", source="snap",
            package_id="snapful", installed_at="", category="Apps",
            details="",
        )
        dialog = DetailsWindow(self.parent, app)
        self.addCleanup(dialog.force_close)

        with patch.object(dialog, "show_non_apt_confirm") as confirm:
            dialog.remove_button.emit("clicked")

        confirm.assert_called_once()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class UpdateResultsDialogTests(_MainWindowHarness, unittest.TestCase):
    """N-3: one-click "Update all" in the existing results dialog.

    Every row starts checked, so the primary button says what the
    first press really does; the select toggles make "all" reachable
    again after a partial pass.
    """

    @staticmethod
    def _message(count):
        return {
            "updates": [
                {"manager": "APT", "id": f"pkg{i}", "detail": "1.0",
                 "scope": None}
                for i in range(count)
            ],
            "checks": [("APT", count)],
            "errors": [],
            "notes": [],
        }

    def _open_results(self, count=3, message=None):
        flow = self.window.begin_flow("update check")
        self.assertIsNotNone(flow)
        captured = []
        real_present = Gtk.Dialog.present

        def record(dialog, *args, **kwargs):
            captured.append(dialog)
            return real_present(dialog, *args, **kwargs)

        with patch.object(Gtk.Dialog, "present", record):
            self.window.updates.on_check_updates_finished(
                flow, Mock(), True, message or self._message(count)
            )

        self.assertTrue(captured, "the results dialog was never presented")
        dialog = captured[0]
        self.addCleanup(dialog.destroy)
        return dialog

    @staticmethod
    def _button(dialog, label):
        for widget in _descendants(dialog):
            if isinstance(widget, Gtk.Button) and widget.get_label() == label:
                return widget
        return None

    def test_all_checked_reads_update_all_and_the_toggles_restore_it(self):
        dialog = self._open_results(3)
        update_button = dialog.get_widget_for_response(Gtk.ResponseType.APPLY)
        rows = [
            widget for widget in _descendants(dialog)
            if isinstance(widget, Gtk.CheckButton)
        ]
        self.assertEqual(len(rows), 3)

        # Everything checked: the first press is an update-all.
        self.assertEqual(update_button.get_label(), "Update all (3)")
        self.assertTrue(update_button.get_sensitive())

        # Select none → the label follows, the action stands down.
        self._button(dialog, "Select none").emit("clicked")
        self.assertEqual(update_button.get_label(), "Update selected (0)")
        self.assertFalse(update_button.get_sensitive())

        # Select all → one click brings the update-all back.
        self._button(dialog, "Select all").emit("clicked")
        self.assertEqual(update_button.get_label(), "Update all (3)")
        self.assertTrue(update_button.get_sensitive())

        # A partial pass reads as what it is.
        rows[0].set_active(False)
        self.assertEqual(update_button.get_label(), "Update selected (2)")

    def test_the_dialog_builds_and_presents_its_controls(self):
        dialog = self._open_results(1)
        self.assertIsNotNone(self._button(dialog, "Select all"))
        self.assertIsNotNone(self._button(dialog, "Select none"))
        self.assertIsNotNone(dialog.get_widget_for_response(Gtk.ResponseType.CLOSE))

    def test_rows_carry_a_changelog_door_only_where_one_exists(self):
        # N-12: the consent rows open the changelog pane — but only
        # for managers that have a changelog to open (Snap: none).
        message = {
            "updates": [
                {"manager": "APT", "id": "browser",
                 "detail": "1.0 → 2.0", "scope": None},
                {"manager": "Flatpak", "id": "org.foo.Bar",
                 "detail": "1.0 → 2.0", "scope": "system",
                 "remote": "flathub",
                 "ref": "app/org.foo.Bar/x86_64/stable"},
                {"manager": "Snap", "id": "snapapp",
                 "detail": "1.0 → 2.0", "scope": None},
            ],
            "checks": [("APT", 1), ("Flatpak (system)", 1), ("Snap", 1)],
            "errors": [],
            "notes": [],
        }
        dialog = self._open_results(message=message)

        rows = [
            widget for widget in _descendants(dialog)
            if isinstance(widget, Gtk.CheckButton)
        ]
        self.assertEqual(len(rows), 3)  # every row is still a consent

        doors = [
            widget for widget in _descendants(dialog)
            if isinstance(widget, Gtk.Button)
            and widget.get_label() == "Changelog"
        ]
        self.assertEqual(len(doors), 2)  # APT and Flatpak, not Snap

        with patch(
            "appector.ui.controllers.updates.show_changelog"
        ) as show:
            doors[0].emit("clicked")
            first = show.call_args
            doors[1].emit("clicked")
            second = show.call_args

        # Each door opens its own row's update: manager, id, and the
        # Flatpak scope/origin/ref fields (None for APT).
        self.assertEqual(show.call_count, 2)
        self.assertEqual(
            first.args, (doors[0], "APT", "browser", None, None, None)
        )
        self.assertEqual(
            second.args,
            (doors[1], "Flatpak", "org.foo.Bar", "system", "flathub",
             "app/org.foo.Bar/x86_64/stable"),
        )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class InstallWorkflowTests(_MainWindowHarness, unittest.TestCase):
    """File installation through the window: progress, refresh, result.

    Only the installer and the async dispatch are stubbed; the dialog, the
    worker loop and the finish handler are the real ones.
    """

    @contextlib.contextmanager
    def _install_workflow(self, installer):
        state = SimpleNamespace(requests=[], message=None)
        real_progress = TaskProgressDialog

        def _inline(work, on_done=None, on_error=None, **kwargs):
            name = kwargs.get("name")
            state.requests.append(name)
            if name == "scan":
                # The refresh is asserted, not performed: do not scan this
                # machine. A coordinator-owned *scan* flow still has to
                # end, or CONCUR-1 would hold the gate for the rest of
                # the test — an ungated scan (running behind another
                # operation's report) owns no flow and is left alone.
                coordinator = self.window.coordinator
                if coordinator.kind == "scan":
                    self.window._release_flow(coordinator.flow)
                return
            try:
                result = work()
            except Exception as error:
                if on_error is not None:
                    on_error(error)
                return
            if on_done is not None:
                on_done(result)

        def _build_progress(*args, **kwargs):
            dialog = real_progress(*args, **kwargs)
            self.addCleanup(dialog.force_close)
            return dialog

        with (
            patch(
                "appector.ui.controllers.scanning.run_async",
                side_effect=_inline,
            ),
            patch(
                "appector.ui.controllers.install_files.run_async",
                side_effect=_inline,
            ),
            patch(
                "appector.ui.controllers.flatpak_install.run_async",
                side_effect=_inline,
            ),
            patch(
                "appector.ui.controllers.install_files.TaskProgressDialog",
                side_effect=_build_progress,
            ),
            patch(
                "appector.ui.controllers.flatpak_install.TaskProgressDialog",
                side_effect=_build_progress,
            ),
            patch(
                "appector.ui.controllers.install_files.install_appimage_batch",
                installer,
            ),
            patch.object(self.window, "show_message") as message,
        ):
            state.message = message
            yield state

    def test_a_successful_install_reports_and_refreshes(self):
        def _install(paths, output_callback=None, delete_source=False):
            if output_callback is not None:
                output_callback("Installing Hero.AppImage…")
            return True, "Hero.AppImage installed.", 1

        with self._install_workflow(Mock(side_effect=_install)) as flow:
            self.window.start_install_files_batch([], [], ["/tmp/Hero.AppImage"])

            progress = self.window.coordinator.dialog
            self.assertIsNotNone(progress, "no install progress dialog appeared")
            self.assertEqual(progress.get_title(), "Installing apps")
            self.assertTrue(_wait_until(lambda: progress._finished))

            self.assertIsNone(
                self.window.coordinator.dialog,
                "a successful install left its progress dialog attached",
            )
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Installation finished")
            self.assertIn("Hero.AppImage installed.", flow.message.call_args.args[1])
            self.assertIn("Installing Hero.AppImage…", InstallWorkflowTests._report(progress))
            self.assertEqual(flow.requests[-1], "scan")
            self.assertFalse(self.window.reload_button.get_sensitive())

    def test_a_failed_install_keeps_the_dialog_and_says_failed(self):
        def _install(paths, output_callback=None, delete_source=False):
            return False, "the file is not executable", 0

        with self._install_workflow(Mock(side_effect=_install)) as flow:
            self.window.start_install_files_batch([], [], ["/tmp/Broken.AppImage"])

            progress = self.window.coordinator.dialog
            self.assertIsNotNone(progress, "no install progress dialog appeared")
            self.assertTrue(_wait_until(lambda: progress._finished))

            self.assertEqual(progress._status_label.get_label(), "Failed.")
            self.assertIs(self.window.coordinator.dialog, progress)
            self.assertTrue(progress.get_can_close())
            flow.message.assert_not_called()
            self.assertIn("the file is not executable", InstallWorkflowTests._report(progress))
            self.assertEqual(flow.requests[-1], "scan")

    def test_the_deb_review_chain_reviews_then_installs_the_staged_files(self):
        # The review chain: prepare dialog -> DebReviewDialog -> Install ->
        # the batch, which must receive the *staged* paths and the review
        # that authorized them, then finish, report and refresh.
        from appector.ui import review_dialogs

        review = SimpleNamespace(
            package_records=[
                {"filename": "hero.deb", "package": "hero", "version": "1.0"}
            ],
            simulation="Inst hero (1.0)",
            staged_paths=["/tmp/staging/hero.deb"],
            original_paths=["/tmp/hero.deb"],
            close=Mock(),
        )
        captured = {}
        real_dialog = review_dialogs.DebReviewDialog

        def _capture(*args, **kwargs):
            dialog = real_dialog(*args, **kwargs)
            captured["review_dialog"] = dialog
            self.addCleanup(dialog.force_close)
            return dialog

        def _install(paths, output_callback=None, delete_source=False, review=None):
            captured["install"] = (list(paths), delete_source, review)
            return True, "hero installed."

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.install_files.review_deb_batch",
            return_value=(review, None),
        ), patch(
            "appector.ui.review_dialogs.DebReviewDialog", side_effect=_capture
        ), patch(
            "appector.ui.controllers.install_files.install_deb_batch",
            side_effect=_install,
        ), patch(
            "appector.ui.controllers.install_files.shutil.which",
            return_value="/usr/bin/apt-get",
        ):
            self.window.install_files.start_deb_install_review(
                ["/tmp/hero.deb"], [], [], [], True, False
            )

            self.assertTrue(
                _wait_until(lambda: "review_dialog" in captured),
                "the deb review dialog never appeared",
            )
            captured["review_dialog"]._on_install_clicked(None)

            self.assertTrue(
                _wait_until(lambda: "install" in captured),
                "confirming the review never ran the batch",
            )
            paths, delete_source, authorized = captured["install"]
            self.assertEqual(paths, review.staged_paths)
            self.assertFalse(delete_source)
            self.assertIs(authorized, review)
            review.close.assert_called_once_with()

            progress = self.window.coordinator.dialog
            self.assertTrue(progress is None or _wait_until(lambda: progress._finished))
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Installation finished")
            self.assertIn("DEB packages installed:", flow.message.call_args.args[1])
            self.assertIn("hero.deb", flow.message.call_args.args[1])
            self.assertEqual(flow.requests[-1], "scan")

    def test_declining_the_deb_review_runs_nothing(self):
        from appector.ui import review_dialogs

        review = SimpleNamespace(
            package_records=[{"filename": "hero.deb"}],
            simulation="",
            staged_paths=["/tmp/staging/hero.deb"],
            original_paths=["/tmp/hero.deb"],
            close=Mock(),
        )
        captured = {}
        real_dialog = review_dialogs.DebReviewDialog

        def _capture(*args, **kwargs):
            dialog = real_dialog(*args, **kwargs)
            captured["review_dialog"] = dialog
            self.addCleanup(dialog.force_close)
            return dialog

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.install_files.review_deb_batch",
            return_value=(review, None),
        ), patch(
            "appector.ui.review_dialogs.DebReviewDialog", side_effect=_capture
        ), patch(
            "appector.ui.controllers.install_files.install_deb_batch"
        ) as install:
            self.window.install_files.start_deb_install_review(
                ["/tmp/hero.deb"], [], [], [], True, False
            )
            self.assertTrue(_wait_until(lambda: "review_dialog" in captured))

            # Cancel, not Install: consent is withheld and the gate reopens.
            # Headless the dialog has no mapped parent, so close() does
            # not reliably deliver "closed"; emit it, as the ui-smoke
            # teardown does for the cancel-on-teardown case.
            captured["review_dialog"].close()
            captured["review_dialog"].emit("closed")

            self.assertTrue(
                _wait_until(lambda: not self.window.coordinator.busy),
                "declining the review left the flow gate closed",
            )
            install.assert_not_called()
            review.close.assert_called_once_with()
            flow.message.assert_not_called()

    def test_a_completion_hook_sees_its_own_batch_outcome(self):
        # The 5.3 self-update registers a hook so it can report the
        # install it handed over: it must receive exactly this batch's
        # result, exactly once — and nothing may be left registered for
        # a later, unrelated install.
        from appector.ui import review_dialogs

        review = SimpleNamespace(
            package_records=[{"filename": "hero.deb"}],
            simulation="",
            staged_paths=["/tmp/staging/hero.deb"],
            original_paths=["/tmp/hero.deb"],
            close=Mock(),
        )
        captured = {}
        real_dialog = review_dialogs.DebReviewDialog

        def _capture(*args, **kwargs):
            dialog = real_dialog(*args, **kwargs)
            captured["review_dialog"] = dialog
            self.addCleanup(dialog.force_close)
            return dialog

        def _install(paths, output_callback=None, delete_source=False, review=None):
            return True, "hero installed."

        hook = Mock()
        self.window.install_files.set_completion_hook(hook)

        with self._install_workflow(Mock()), patch(
            "appector.ui.controllers.install_files.review_deb_batch",
            return_value=(review, None),
        ), patch(
            "appector.ui.review_dialogs.DebReviewDialog", side_effect=_capture
        ), patch(
            "appector.ui.controllers.install_files.install_deb_batch",
            side_effect=_install,
        ), patch(
            "appector.ui.controllers.install_files.shutil.which",
            return_value="/usr/bin/apt-get",
        ):
            self.window.install_files.start_deb_install_review(
                ["/tmp/hero.deb"], [], [], [], True, False
            )
            self.assertTrue(_wait_until(lambda: "review_dialog" in captured))
            captured["review_dialog"]._on_install_clicked(None)
            self.assertTrue(
                _wait_until(lambda: hook.called),
                "the completion hook never fired for its own batch",
            )

        hook.assert_called_once()
        self.assertTrue(hook.call_args.args[0])
        self.assertIsNone(self.window.install_files._completion_hook)
        self.assertIsNone(self.window.install_files._hook_flow)

    def test_declining_the_review_tells_the_hook_that_nothing_ran(self):
        # A declined review never reaches the batch, so the hook would
        # otherwise wait for a completion that can never come — and the
        # caller would keep its "install in progress" state forever.
        from appector.ui import review_dialogs

        review = SimpleNamespace(
            package_records=[{"filename": "hero.deb"}],
            simulation="",
            staged_paths=["/tmp/staging/hero.deb"],
            original_paths=["/tmp/hero.deb"],
            close=Mock(),
        )
        captured = {}
        real_dialog = review_dialogs.DebReviewDialog

        def _capture(*args, **kwargs):
            dialog = real_dialog(*args, **kwargs)
            captured["review_dialog"] = dialog
            self.addCleanup(dialog.force_close)
            return dialog

        hook = Mock()
        self.window.install_files.set_completion_hook(hook)

        with self._install_workflow(Mock()), patch(
            "appector.ui.controllers.install_files.review_deb_batch",
            return_value=(review, None),
        ), patch(
            "appector.ui.review_dialogs.DebReviewDialog", side_effect=_capture
        ), patch(
            "appector.ui.controllers.install_files.install_deb_batch"
        ) as install:
            self.window.install_files.start_deb_install_review(
                ["/tmp/hero.deb"], [], [], [], True, False
            )
            self.assertTrue(_wait_until(lambda: "review_dialog" in captured))

            captured["review_dialog"].close()
            captured["review_dialog"].emit("closed")
            self.assertTrue(
                _wait_until(lambda: hook.called),
                "the completion hook was never told the batch was abandoned",
            )

        hook.assert_called_once()
        self.assertFalse(hook.call_args.args[0])
        install.assert_not_called()
        self.assertIsNone(self.window.install_files._completion_hook)

    def test_the_flatpakref_review_installs_the_staged_bytes(self):
        # S3: what Flatpak installs is the reviewed, staged copy — never the
        # original path, which could be replaced after the review.
        review = SimpleNamespace(
            texts=["hero.flatpakref: Url=https://example.com/hero.flatpakrepo"],
            fields_by_path={
                "/tmp/hero.flatpakref": {
                    "Url": "https://example.com/hero.flatpakrepo"
                }
            },
            entries={"/tmp/hero.flatpakref": "/tmp/staging/0000-hero.flatpakref"},
            close=Mock(),
        )
        captured = {}
        from appector.ui import review_dialogs

        real_dialog = review_dialogs.FlatpakRefReviewDialog

        def _capture(*args, **kwargs):
            dialog = real_dialog(*args, **kwargs)
            captured["review_dialog"] = dialog
            self.addCleanup(dialog.force_close)
            return dialog

        def _install(paths, user_install, output_callback=None,
                     delete_source=False, reviewed_fields_by_path=None,
                     staged_by_path=None):
            captured["fields"] = reviewed_fields_by_path
            captured["staged"] = staged_by_path
            return True, "hero.flatpakref installed.", 1

        with self._install_workflow(Mock()) as flow, patch(
            "appector.managers.flatpak.FlatpakRefReview", return_value=review
        ), patch(
            "appector.ui.controllers.install_files.FlatpakRefReviewDialog",
            side_effect=_capture,
        ), patch(
            "appector.ui.controllers.install_files.install_flatpak_ref_batch",
            side_effect=_install,
        ), patch(
            "appector.ui.controllers.install_files.shutil.which",
            return_value="/usr/bin/flatpak",
        ):
            self.window.install_files._confirm_appimage_install(
                [], ["/tmp/hero.flatpakref"], [], [], True, False
            )

            self.assertTrue(
                _wait_until(lambda: "review_dialog" in captured),
                "the flatpakref review dialog never appeared",
            )
            captured["review_dialog"]._on_install_clicked(None)

            self.assertTrue(_wait_until(lambda: "staged" in captured))
            self.assertEqual(captured["staged"], review.entries)
            self.assertEqual(captured["fields"], review.fields_by_path)
            self.assertTrue(
                _wait_until(lambda: flow.message.called),
                "the flatpakref install never reached its finish handler",
            )
            review.close.assert_called_once_with()
            self.assertEqual(flow.requests[-1], "scan")

    def test_a_mixed_file_batch_routes_each_format_to_its_installer(self):
        calls = {}

        def _deb(paths, output_callback=None, delete_source=False, review=None):
            calls["deb"] = (list(paths), delete_source)
            return True, "hero.deb installed."

        def _ref(paths, user_install, output_callback=None, delete_source=False,
                 reviewed_fields_by_path=None, staged_by_path=None):
            calls["ref"] = (list(paths), user_install, delete_source)
            return True, "hero.flatpakref installed.", 1

        def _appimage(paths, output_callback=None, delete_source=False):
            calls["appimage"] = (list(paths), delete_source)
            return True, "Hero.AppImage installed.", 1

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.install_files.install_deb_batch",
            side_effect=_deb,
        ), patch(
            "appector.ui.controllers.install_files.install_flatpak_ref_batch",
            side_effect=_ref,
        ), patch(
            "appector.ui.controllers.install_files.install_appimage_batch",
            side_effect=_appimage,
        ), patch(
            "appector.ui.controllers.install_files.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}",
        ):
            self.window.start_install_files_batch(
                ["/tmp/hero.deb"],
                ["/tmp/hero.flatpakref"],
                ["/tmp/Hero.AppImage"],
                user_install=False,
                delete_source=True,
            )

            self.assertTrue(_wait_until(lambda: len(calls) == 3))
            self.assertEqual(calls["deb"], (["/tmp/hero.deb"], True))
            self.assertEqual(calls["ref"], (["/tmp/hero.flatpakref"], False, True))
            self.assertEqual(calls["appimage"], (["/tmp/Hero.AppImage"], True))

            self.assertTrue(
                _wait_until(lambda: flow.message.called),
                "the mixed batch never reached its finish handler",
            )
            flow.message.assert_called_once()
            summary = flow.message.call_args.args[1]
            self.assertIn("DEB packages installed:", summary)
            self.assertIn("Flatpak references:", summary)
            self.assertIn("AppImages:", summary)
            self.assertEqual(flow.requests[-1], "scan")

    def test_the_delete_source_checkbox_reaches_the_batch(self):
        # The install dialog's checkbox is the only thing that decides
        # delete_source; it must survive the routing into the batch.
        dialog = SimpleNamespace(
            install_button=SimpleNamespace(get_sensitive=lambda: True),
            mode_id_button=SimpleNamespace(get_active=lambda: 0),
            user_check=SimpleNamespace(get_active=lambda: True),
            flatpakref_paths=["/tmp/hero.flatpakref"],
            delete_source_check=SimpleNamespace(get_active=lambda: True),
            status_label=SimpleNamespace(set_label=Mock()),
            destroy=Mock(),
        )

        with patch.object(
            self.window.install_files, "_confirm_appimage_install"
        ) as confirm:
            self.window.install_dialog.on_flatpak_install_response(
                dialog, Gtk.ResponseType.OK
            )

        confirm.assert_called_once_with(
            [], ["/tmp/hero.flatpakref"], [], [], True, True
        )
        dialog.destroy.assert_called_once_with()

    def test_a_dropped_bundle_opens_the_install_dialog(self):
        # N-7: a .flatpak dropped on the window is a first-class install
        # file — it joins the same dialog flow as .deb/.flatpakref.
        with (
            patch.object(
                self.window.install_dialog,
                "_paths_from_file_list",
                return_value=["/tmp/hero.flatpak"],
            ),
            patch.object(self.window, "on_install_clicked") as clicked,
            patch.object(self.window, "show_message") as message,
        ):
            handled = self.window.install_dialog.on_main_files_dropped(
                None, None, 0, 0
            )

        self.assertTrue(handled)
        clicked.assert_called_once_with(initial_paths=["/tmp/hero.flatpak"])
        message.assert_not_called()

    def test_a_dropped_unsupported_file_warns_and_installs_nothing(self):
        with (
            patch.object(
                self.window.install_dialog,
                "_paths_from_file_list",
                return_value=["/tmp/notes.txt"],
            ),
            patch.object(self.window, "on_install_clicked") as clicked,
            patch.object(self.window, "show_message") as message,
        ):
            handled = self.window.install_dialog.on_main_files_dropped(
                None, None, 0, 0
            )

        self.assertFalse(handled)
        clicked.assert_not_called()
        message.assert_called_once()
        self.assertEqual(message.call_args.args[2], Gtk.MessageType.WARNING)

    def test_selecting_a_deb_enables_the_install_button(self):
        # Regression: classify_install_paths returns five buckets — the
        # offline .flatpak bundle included — while the dialog's state
        # handler unpacked four. Every selection therefore raised, so
        # the Install button stayed dead for browse, for a drop into the
        # dialog and for a drop on the window alike.
        from appector.ui import install_dialog as dialog_module

        original = dialog_module.build_install_dialog
        captured = {}

        def capture(*args, **kwargs):
            dialog = original(*args, **kwargs)
            captured["dialog"] = dialog
            return dialog

        with (
            patch.object(dialog_module, "build_install_dialog", capture),
            patch("appector.ui.controllers.install_dialog.run_async"),
        ):
            self.window.install_dialog.show_install_dialog(
                initial_paths=["/tmp/hero.deb"]
            )

        dialog = captured["dialog"]
        self.assertEqual(dialog.flatpakref_paths, ["/tmp/hero.deb"])
        self.assertEqual(dialog.file_entry.get_text(), "/tmp/hero.deb")
        self.assertTrue(
            dialog.install_button.get_sensitive(),
            "a selected .deb must enable the Install button",
        )
        self.assertIn("1 .deb", dialog.status_label.get_text())

        # The same state the browse callback writes.
        self.window.install_dialog._set_installer_dialog_paths(
            dialog, ["/tmp/other.deb", "/tmp/notes.txt"]
        )
        self.assertFalse(
            dialog.install_button.get_sensitive(),
            "an unsupported file must not be installable",
        )
        self.window.install_dialog._set_installer_dialog_paths(
            dialog, ["/tmp/hero.deb"]
        )
        self.assertTrue(dialog.install_button.get_sensitive())

        # …and the response routes into the deb review with its bucket.
        with patch.object(
            self.window.install_files, "_confirm_appimage_install"
        ) as confirm:
            self.window.install_dialog.on_flatpak_install_response(
                dialog, Gtk.ResponseType.OK
            )

        confirm.assert_called_once_with(
            ["/tmp/hero.deb"], [], [], [], True, False
        )

    def test_an_already_installed_deb_informs_instead_of_reviewing(self):
        # Reinstalling the exact version already on the system is a
        # no-op: the review's fast path returns an informational
        # message, and the dialog must present it as such — an INFO
        # message, an "ok" flow outcome, and a pending completion
        # hook told its batch never began.
        from appector.managers.deb import AlreadyInstalledMessage

        install_files = self.window.install_files
        hook = Mock()
        install_files.set_completion_hook(hook)
        flow = self.window.begin_flow("deb install")
        self.assertIsNotNone(flow)

        with (
            patch.object(self.window, "show_message") as message,
            patch.object(self.window, "_close_flow_dialog") as close_dialog,
            patch.object(self.window, "_finish_flow") as finish,
            patch.object(self.window, "_release_flow") as release,
        ):
            install_files.on_deb_install_review_ready(
                flow,
                None,
                None,
                AlreadyInstalledMessage(
                    "example 1.0 (all) is already installed on this system."
                ),
                [],
                [],
                [],
                False,
                False,
            )

        message.assert_called_once()
        self.assertEqual(message.call_args.args[0], "Already installed")
        self.assertIn("already installed", message.call_args.args[1])
        self.assertEqual(message.call_args.args[2], Gtk.MessageType.INFO)
        finish.assert_called_once_with(flow, "ok")
        release.assert_called_once_with(flow)
        close_dialog.assert_called_once()
        hook.assert_called_once_with(False, "Already installed.")

    def test_an_unreviewable_deb_is_still_reported_as_an_error(self):
        # A plain failure keeps the old behaviour: error dialog, failed
        # flow — the already-installed notice must not soften it.
        install_files = self.window.install_files
        flow = self.window.begin_flow("deb install")
        self.assertIsNotNone(flow)

        with (
            patch.object(self.window, "show_message") as message,
            patch.object(self.window, "_close_flow_dialog"),
            patch.object(self.window, "_finish_flow") as finish,
            patch.object(self.window, "_release_flow"),
        ):
            install_files.on_deb_install_review_ready(
                flow, None, None, "dpkg-deb exploded", [], [], [], False, False
            )

        message.assert_called_once()
        self.assertEqual(
            message.call_args.args[0], "Could not review Debian package"
        )
        self.assertEqual(message.call_args.args[2], Gtk.MessageType.ERROR)
        finish.assert_called_once_with(flow, "failed")

    def test_the_bundle_consent_routes_into_the_batch(self):
        # The bundle warning is the consent step; the batch only starts
        # when the user presses Continue, with every bucket preserved.
        captured = {}

        def _capture(title, text, _label, on_confirm):
            captured["title"] = title
            captured["text"] = text
            captured["confirm"] = on_confirm

        with (
            patch.object(
                self.window, "_show_confirm_dialog", side_effect=_capture
            ),
            patch.object(
                self.window.install_files, "start_install_files_batch"
            ) as batch,
        ):
            self.window.install_files._confirm_appimage_install(
                [], [], [], ["/tmp/hero.flatpak"], True, False
            )

            self.assertIn("Flatpak bundle", captured["title"])
            self.assertIn("hero.flatpak", captured["text"])
            self.assertIn("trust", captured["text"])
            batch.assert_not_called()  # consent precedes any install

            captured["confirm"]()
            batch.assert_called_once_with(
                [], [], [], ["/tmp/hero.flatpak"], True, False
            )

    def test_the_bundle_bucket_runs_inside_the_batch(self):
        calls = {}

        def _bundle(paths, user_install=True, output_callback=None,
                    delete_source=False):
            calls["bundle"] = (list(paths), user_install, delete_source)
            if output_callback is not None:
                output_callback("Installing hero.flatpak…")
            return True, "hero.flatpak installed.", 1

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.install_files.install_flatpak_bundle_batch",
            side_effect=_bundle,
        ), patch(
            "appector.ui.controllers.install_files.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}",
        ):
            self.window.start_install_files_batch(
                [], [], [], ["/tmp/hero.flatpak"], user_install=False
            )

            self.assertTrue(_wait_until(lambda: "bundle" in calls))
            self.assertEqual(
                calls["bundle"], (["/tmp/hero.flatpak"], False, False)
            )
            self.assertTrue(_wait_until(lambda: flow.message.called))
            summary = flow.message.call_args.args[1]
            self.assertIn("Flatpak bundles:", summary)
            self.assertIn("hero.flatpak installed.", summary)
            self.assertEqual(flow.requests[-1], "scan")

    def test_flatpakref_app_id_batch_runs_in_the_install_controller(self):
        # A-01 seam 6: the flatpakref browsing + app-id batch flow is
        # owned by the install controller; the window's install dialog
        # only routes its callbacks to it.
        self.assertIs(self.window.install_files.window, self.window)

        def _install(app_ids, user_install, output_callback=None):
            if output_callback is not None:
                output_callback("Installing org.foo.Bar…")
            return True, "org.foo.Bar installed.", 1

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.install_files.install_flatpak_app_id_batch",
            side_effect=_install,
        ) as install:
            self.window.install_files.start_flatpak_app_id_batch_install(
                ["org.foo.Bar"], True
            )

            progress = self.window.coordinator.dialog
            self.assertIsNotNone(
                progress, "no flatpak batch progress dialog appeared"
            )
            self.assertEqual(progress.get_title(), "Installing Flatpak apps")
            self.assertTrue(_wait_until(lambda: progress._finished))

            install.assert_called_once()
            self.assertIsNone(
                self.window.coordinator.dialog,
                "a successful flatpak batch left its dialog attached",
            )
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Installation finished")
            self.assertIn(
                "org.foo.Bar installed.", flow.message.call_args.args[1]
            )

    def test_flatpak_install_runs_in_its_own_controller(self):
        # A-01 seam 7: the flatpak source install and the Add-Flathub
        # remote flow live in their own controller; the install
        # dialog's response handler routes to it.
        self.assertIs(self.window.flatpak_install.window, self.window)

        def _install(
            source_type,
            value,
            user_install,
            output_callback=None,
            delete_source=False,
        ):
            if output_callback is not None:
                output_callback("Installing org.foo.Bar…")
            return True, "org.foo.Bar installed."

        with self._install_workflow(Mock()) as flow, patch(
            "appector.ui.controllers.flatpak_install.install_flatpak_source",
            side_effect=_install,
        ) as install:
            self.window.flatpak_install.start_flatpak_install(
                "id", "org.foo.Bar", True
            )

            progress = self.window.coordinator.dialog
            self.assertIsNotNone(
                progress, "no flatpak install progress dialog appeared"
            )
            self.assertEqual(progress.get_title(), "Installing Flatpak")
            self.assertTrue(_wait_until(lambda: progress._finished))

            install.assert_called_once()
            self.assertIsNone(
                self.window.coordinator.dialog,
                "a successful flatpak install left its dialog attached",
            )
            flow.message.assert_called_once()
            self.assertEqual(flow.message.call_args.args[0], "Installation finished")
            self.assertIn(
                "Flatpak installation completed successfully.",
                flow.message.call_args.args[1],
            )

    def test_install_dialog_wiring_lives_in_its_own_controller(self):
        # A-01 seam 8: the install dialog's builder wiring, state
        # handlers and response routing are owned by
        # InstallDialogController; the window only registers the main
        # window's drop target through it.
        self.assertIs(self.window.install_dialog.window, self.window)
        self.assertFalse(
            hasattr(type(self.window), "on_flatpak_install_response"),
            "the install dialog's response handler still sits on the window",
        )

        with (
            patch("appector.ui.install_dialog.build_install_dialog") as build,
            patch("appector.ui.controllers.install_dialog.run_async"),
        ):
            self.window.install_dialog.show_install_dialog()

        build.assert_called_once()
        build.return_value.present.assert_called_once()

    def test_filtering_lives_in_its_own_controller(self):
        # A-01 seam 9: the filtering + sorting state and handlers are
        # owned by FilteringController; the window wires its widgets
        # to it.
        self.assertIs(self.window.filtering.window, self.window)
        self.assertFalse(
            hasattr(type(self.window), "filter_func"),
            "the list predicate still sits on the window",
        )
        self.assertFalse(
            hasattr(type(self.window), "on_sorter_changed"),
            "the sorter handler still sits on the window",
        )

        # The toggle drives the window-owned state through the controller…
        button = Mock()
        button.get_active.return_value = True
        self.window.filtering.on_marked_only_toggled(button)
        self.assertTrue(self.window.marked_only)

        # …and the predicate decides visibility from that state.
        from appector.app_item import AppItem
        from appector.models import AppEntry

        item = AppItem(
            AppEntry(
                name="x",
                manager="APT",
                source="s",
                package_id="p",
                is_gui_app=True,
            )
        )
        self.assertFalse(
            self.window.filtering.filter_func(item),
            "marked-only must hide an unmarked item",
        )
        button.get_active.return_value = False
        self.window.filtering.on_marked_only_toggled(button)
        self.assertTrue(
            self.window.filtering.filter_func(item),
            "clearing marked-only must show the item again",
        )

    def test_selection_bookkeeping_lives_in_its_own_controller(self):
        # A-01 seam 10: selection counts + UI updates are owned by
        # SelectionController; the window keeps get_selected_items as
        # the pinned entry point for tests and action handlers.
        self.assertIs(self.window.selection_ui.window, self.window)
        self.assertFalse(
            hasattr(type(self.window), "update_selection_ui"),
            "selection UI bookkeeping still sits on the window",
        )
        self.assertFalse(
            hasattr(type(self.window), "on_selection_changed"),
            "the selection-changed handler still sits on the window",
        )

        # The pinned delegate reaches the controller.
        self.assertEqual(self.window.get_selected_items(), [])

        # And the controller updates the window-owned UI from it.
        self.window.selection_ui.update_selection_ui()
        self.assertEqual(self.window.selected_count, 0)
        self.assertFalse(self.window._selection_ui_pending)

    def test_mark_lifecycle_lives_in_its_own_controller(self):
        # A-01 seam 11: mark persistence + marking + bulk marking are
        # owned by MarksController; the window keeps the pinned button
        # handlers as one-line delegates.
        self.assertIs(self.window.marks.window, self.window)
        for attr in ("mark_items", "update_marked_ui", "load_marked_keys"):
            self.assertFalse(
                hasattr(type(self.window), attr),
                f"{attr} still sits on the window",
            )
        self.assertTrue(hasattr(type(self.window), "on_mark_clicked"))

        # The pinned delegate still reaches the controller.
        self.window.save_marked_keys()

        # And the controller drives the window-owned mark state.
        from appector.actions import app_key
        from appector.app_item import AppItem
        from appector.models import AppEntry

        item = AppItem(
            AppEntry(
                name="x",
                manager="APT",
                source="s",
                package_id="p",
                is_gui_app=True,
            )
        )
        self.window.marks.mark_items([item])
        key = app_key(item)
        self.assertIn(key, self.window.marked_keys)
        # Leave no trace for the other tests.
        self.window.marks.unmark_items([item])
        self.assertNotIn(key, self.window.marked_keys)

    def test_scope_filter_lives_in_its_own_controller(self):
        # A-01 seam 12: the scope-filter region is owned by
        # ScopeController; the window keeps set_scope as the state
        # switchboard and the remove-marked delegate.
        self.assertIs(self.window.scope_filter.window, self.window)
        for attr in (
            "on_scope_toggled",
            "_sync_legacy_scope_flags",
            "_entry_hidden_by_advanced_options",
        ):
            self.assertFalse(
                hasattr(type(self.window), attr),
                f"{attr} still sits on the window",
            )
        self.assertTrue(hasattr(type(self.window), "set_scope"))

        # The toggle drives the window-owned scope state through it.
        button = Mock()
        button.get_active.return_value = True
        self.window.scope_filter.on_scope_toggled(button, "apps")
        self.assertEqual(self.window.scope, "apps")
        self.assertFalse(self.window.show_advanced_apps)
        self.assertFalse(self.window.show_leftovers)

    def test_message_dialogs_live_in_their_own_controller(self):
        # A-01 seam 13: the Adw alert builders are owned by
        # DialogsController; the window keeps both names as one-line
        # delegates because tests patch them on the window instance.
        self.assertIs(self.window.dialogs.window, self.window)

        # The window delegates reach the controller…
        with patch.object(
            self.window.dialogs, "show_message", return_value="sent"
        ) as real:
            self.assertEqual(self.window.show_message("T", "M"), "sent")
            real.assert_called_once_with("T", "M", None)

        with patch.object(self.window.dialogs, "_show_confirm_dialog") as real:
            self.window._show_confirm_dialog("T", "M", "OK", lambda: None)
            real.assert_called_once()

        # …and the controller builds the real Adw alert (G-09).
        dialog = self.window.dialogs.show_message(
            "Something happened", "Details."
        )
        self.assertIsNotNone(dialog)

    def test_remaining_dialog_builders_live_in_ui(self):
        # A-01 seam 14: the remaining dialog builders — about, the
        # shortcuts window and the export chooser — leave window.py;
        # the shortcut tables move to appector/ui/ so the controller
        # can build the help without importing the window.
        from appector import window as window_module
        from appector.ui import shortcuts as shortcuts_module

        self.assertFalse(hasattr(window_module, "SHORTCUT_GROUPS"))
        self.assertTrue(hasattr(shortcuts_module, "SHORTCUT_GROUPS"))
        self.assertFalse(
            hasattr(type(self.window), "_show_export_app_list_dialog"),
            "the export chooser still sits on the window",
        )
        self.assertFalse(
            hasattr(type(self.window), "on_export_app_list_chooser_response"),
            "the chooser callback still sits on the window",
        )
        # The string-pinned window actions stay as delegates.
        self.assertTrue(hasattr(type(self.window), "show_about_dialog"))
        self.assertTrue(hasattr(type(self.window), "show_shortcuts_window"))

        # The pinned export handlers reach the controller.
        with patch.object(
            self.window.dialogs, "_show_export_app_list_dialog"
        ) as real:
            self.window.on_export_app_list_clicked()
            real.assert_called_once_with("csv")
            self.window.on_export_app_list_json_clicked()
            real.assert_called_with("json")

        # The moved builder still constructs — and parents on the window.
        with patch("appector.ui.controllers.dialogs.Gtk.FileDialog") as fd:
            self.window.dialogs._show_export_app_list_dialog("csv")
            fd.new.return_value.save.assert_called_once()
            self.assertIs(
                fd.new.return_value.save.call_args.args[0], self.window
            )

    def test_columns_are_resizable_and_not_fixed_width(self):
        # GTK 4: a column with a fixed width cannot be resized by the user.
        # Every column used to be fixed (Name at 340 px), so the dividers
        # did nothing and Name took all the width.
        for key, column in self.window.column_widgets.items():
            self.assertEqual(
                column.get_fixed_width(), -1, f"{key} is fixed"
            )
            if key == "marked":
                self.assertFalse(column.get_resizable(), key)
            else:
                self.assertTrue(column.get_resizable(), key)

        # Name does not expand: GTK resets a dragged width on an expanding
        # column, which is why Name could not be resized. Only the last
        # visible column expands, so the table reaches the window edge.
        # Installed is always visible now, so as the last column it
        # takes the expanding role.
        self.assertFalse(self.window.column_widgets["name"].get_expand())
        self.assertFalse(self.window.column_widgets["source"].get_expand())
        installed = self.window.column_widgets["installed"]
        self.assertTrue(installed.get_visible())
        self.assertTrue(installed.get_expand())
        self.assertFalse(self.window.column_widgets["version"].get_expand())

    def test_columns_stop_at_a_minimum_width(self):
        # GTK 4 sets fixed-width to 0 on a divider drag to the left edge,
        # which hid the column and its title.
        from appector.ui.controllers import columns as columns_module

        for key, column in self.window.column_widgets.items():
            if key == "marked":
                continue
            column.set_fixed_width(0)
            self.assertEqual(
                column.get_fixed_width(),
                columns_module.MIN_COLUMN_WIDTH,
                key,
            )
            wider = columns_module.MIN_COLUMN_WIDTH + 40
            column.set_fixed_width(wider)
            self.assertEqual(column.get_fixed_width(), wider, key)

    def test_closing_the_export_chooser_is_not_an_error(self):
        # U6: closing the save dialog without saving raised a GtkDialogError
        # and the user saw "Export failed: gtk-dialog-error-quark: Dismissed
        # by user (2)". Code 2 is CANCELLED; only 0/1 were treated as cancel.
        for file_format in ("csv", "json"):
            with patch(
                "appector.ui.controllers.dialogs.Gtk.FileDialog"
            ) as fd, patch.object(self.window, "show_message") as message:
                self.window.dialogs._show_export_app_list_dialog(file_format)
                on_saved = fd.new.return_value.save.call_args.args[2]

                class Dismissed(Exception):
                    domain = "gtk-dialog-error-quark"
                    code = 2

                chooser = Mock()
                chooser.save_finish.side_effect = Dismissed(
                    "gtk-dialog-error-quark: Dismissed by user (2)"
                )
                on_saved(chooser, Mock())
            message.assert_not_called()

    def test_scanning_region_lives_in_its_own_controller(self):
        # A-01 seam 15: the scanning workflow — the reload entry
        # points, the scan worker, list population and the scan banner
        # — is owned by ScanningController; the window keeps the three
        # pinned names (string-resolved refresh action, controller /
        # details-window call sites, direct test calls) as delegates.
        from appector.ui.controllers.scanning import ScanningController

        self.assertIsInstance(self.window.scanning, ScanningController)
        self.assertIs(self.window.scanning.window, self.window)

        with patch.object(self.window.scanning, "reload") as real:
            self.window.reload()
            real.assert_called_once_with()

        with patch.object(self.window.scanning, "on_reload_clicked") as real:
            self.window.on_reload_clicked(self.window.reload_button)
            real.assert_called_once_with(
                self.window.reload_button, gated=True
            )

        with patch.object(self.window.scanning, "populate_apps") as real:
            self.window.populate_apps([], [])
            real.assert_called_once_with([], [], flow=None)

        # The helpers left MainWindow for the controller.
        for name in (
            "scan_worker",
            "rebuild_list",
            "detect_duplicates",
            "_update_scan_banner",
            "on_scan_banner_details",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.scanning, name))

    def test_column_regions_live_in_their_own_controller(self):
        # A-01 seam 16: the four column-view regions — helpers,
        # checkbox, icon+name and the details activator — are owned by
        # ColumnsController; the window keeps the externally connected
        # or controller-called names as delegates.
        from appector.ui.controllers.columns import ColumnsController

        self.assertIsInstance(self.window.columns, ColumnsController)
        self.assertIs(self.window.columns.window, self.window)

        # The pinned delegates forward to the controller.
        with patch.object(self.window.columns, "_apply_mark_state") as real:
            self.window._apply_mark_state()
            real.assert_called_once_with(None)

        with patch.object(self.window.columns, "on_check_toggled") as real:
            self.window.on_check_toggled("check", "item")
            real.assert_called_once_with("check", "item")

        with patch.object(self.window.columns, "on_activate") as real:
            self.window.on_activate("view", 3)
            real.assert_called_once_with("view", 3)

        # The builders and helpers left MainWindow.
        for name in (
            "create_column",
            "create_check_column",
            "create_name_column",
            "create_manager_column",
            "set_image_from_icon",
            "_icon_pixbuf_cache",
            "on_setup_cell",
            "on_bind_cell",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.columns, name))

        # The installed-column toggle was removed outright: the column
        # is always visible, so neither the window nor the controller
        # keeps a visibility switch.
        for name in (
            "_set_installed_column_visible",
            "on_toggle_installed_column",
        ):
            self.assertFalse(hasattr(type(self.window), name))
            self.assertFalse(
                hasattr(self.window.columns, name),
                f"columns still owns {name}",
            )
        self.assertFalse(hasattr(self.window, "show_installed_column"))

    def test_context_menu_region_lives_in_its_own_controller(self):
        # A-01 seam 17: the right-click hit-testing and the context
        # action handlers are owned by ContextMenuController; the
        # window keeps the externally wired names (four string-resolved
        # add_context_action handlers + the gesture connect) as
        # delegates, and get_selected_items stays on the window.
        from appector.ui.controllers.context_menu import (
            ContextMenuController,
        )

        self.assertIsInstance(
            self.window.context_menu, ContextMenuController
        )
        self.assertIs(self.window.context_menu.window, self.window)

        # The pinned delegates forward to the controller.
        with patch.object(
            self.window.context_menu, "on_action_mark_selected"
        ) as real:
            self.window.on_action_mark_selected("action", "param")
            real.assert_called_once_with("action", "param")

        with patch.object(
            self.window.context_menu, "on_action_details"
        ) as real:
            self.window.on_action_details("action", "param")
            real.assert_called_once_with("action", "param")

        with patch.object(
            self.window.context_menu, "on_right_click_released"
        ) as real:
            self.window.on_right_click_released(None, 1, 2, 3, view="v")
            real.assert_called_once_with(None, 1, 2, 3, view="v")

        # The string-pinned handlers stay on the window as delegates
        # (add_context_action resolves them by name)…
        for name in (
            "on_action_unmark_selected",
            "on_action_remove_marked",
        ):
            self.assertTrue(
                hasattr(type(self.window), name),
                f"MainWindow lost the pinned {name}",
            )

        # …while the geometry helpers left for the controller.
        for name in (
            "get_row_item_at_y",
            "get_position_of_item",
            "_grid_item_at",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.context_menu, name))

        # The selection entry point stays a window delegate.
        self.assertTrue(hasattr(type(self.window), "get_selected_items"))

    def test_grid_view_region_lives_in_its_own_controller(self):
        # A-01 seam 18: the grid card factories and the view-mode
        # toggle are owned by GridViewController; the window keeps the
        # toggle as a delegate (residuals signature pin + init wiring).
        from appector.ui.controllers.grid_view import GridViewController

        self.assertIsInstance(self.window.grid_ui, GridViewController)
        self.assertIs(self.window.grid_ui.window, self.window)

        # The pinned delegate forwards to the controller.
        with patch.object(
            self.window.grid_ui, "on_view_mode_toggled"
        ) as real:
            self.window.on_view_mode_toggled("button", "grid")
            real.assert_called_once_with("button", "grid")

        # The cell factories left MainWindow.
        for name in ("on_setup_grid_item", "on_bind_grid_item"):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.grid_ui, name))

        # The toggle stays on the window (signature pin).
        self.assertTrue(hasattr(type(self.window), "on_view_mode_toggled"))

    def test_flow_region_lives_in_its_own_controller(self):
        # A-01 seam 19: the CONCUR-1 flow helpers are owned by
        # FlowController; the window keeps the four entry points the
        # other controllers and tests reach (cross-module call sites)
        # as delegates, and the coordinator observer reroutes to the
        # controller.
        from appector.ui.controllers.flow import FlowController

        self.assertIsInstance(self.window.flow_ui, FlowController)
        self.assertIs(self.window.flow_ui.window, self.window)

        # The pinned delegates forward to the controller.
        with patch.object(
            self.window.flow_ui, "begin_flow", return_value="f"
        ):
            self.assertEqual(self.window.begin_flow("scan"), "f")

        with patch.object(self.window.flow_ui, "_finish_flow") as real:
            self.window._finish_flow("flow", "ok", 3)
            real.assert_called_once_with("flow", "ok", 3)

        with patch.object(self.window.flow_ui, "_release_flow") as real:
            self.window._release_flow("flow")
            real.assert_called_once_with("flow")

        with patch.object(self.window.flow_ui, "_close_flow_dialog") as real:
            self.window._close_flow_dialog(
                "dialog", outcome="failed", message="m"
            )
            real.assert_called()
            self.assertEqual(real.call_args.args[0], "dialog")
            self.assertEqual(real.call_args.kwargs["outcome"], "failed")
            self.assertEqual(real.call_args.kwargs["message"], "m")

        # The observer left MainWindow (both init wiring and the
        # restore-time call reroute to the controller).
        self.assertFalse(hasattr(type(self.window), "_on_flow_changed"))
        self.assertTrue(hasattr(self.window.flow_ui, "_on_flow_changed"))

        # The four cross-module entry points stay window delegates.
        for name in (
            "begin_flow",
            "_finish_flow",
            "_release_flow",
            "_close_flow_dialog",
        ):
            self.assertTrue(
                hasattr(type(self.window), name),
                f"MainWindow lost the pinned {name}",
            )

    def test_empty_state_region_lives_in_its_own_controller(self):
        # A-01 seam 20: the empty-state region is owned by
        # EmptyStateController; the window keeps the residuals-pinned
        # observer and the cross-module refresh entry as delegates,
        # while the unpinned clear-filters handler reroutes away.
        from appector.ui.controllers.empty_state import EmptyStateController

        self.assertIsInstance(
            self.window.empty_state, EmptyStateController
        )
        self.assertIs(self.window.empty_state.window, self.window)

        # The pinned delegates forward to the controller.
        with patch.object(
            self.window.empty_state, "update_empty_state"
        ) as real:
            self.window.update_empty_state()
            real.assert_called_once_with()

        with patch.object(
            self.window.empty_state, "on_filter_items_changed"
        ) as real:
            self.window.on_filter_items_changed("widget")
            real.assert_called_once_with("widget")

        # The helpers and the unpinned clear-filters handler left
        # MainWindow (its init connect reroutes to the controller).
        for name in (
            "_update_count_label",
            "_update_empty_state_idle",
            "on_clear_filters_clicked",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.empty_state, name))

        # The signature-pinned / cross-module entry points stay.
        for name in ("on_filter_items_changed", "update_empty_state"):
            self.assertTrue(
                hasattr(type(self.window), name),
                f"MainWindow lost the pinned {name}",
            )

    def test_context_menu_wiring_lives_in_its_own_controller(self):
        # A-01 seam 21: the context-menu model + action-state wiring
        # joins ContextMenuController. Both are reached cross-module
        # (context_menu / marks / selection controllers), so the window
        # keeps them as delegates.
        from appector.ui.controllers.context_menu import (
            ContextMenuController,
        )

        self.assertIsInstance(
            self.window.context_menu, ContextMenuController
        )

        with patch.object(
            self.window.context_menu, "build_context_menu_model"
        ) as real:
            real.return_value = "model"
            self.assertEqual(self.window.build_context_menu_model(), "model")
            real.assert_called_once_with()

        with patch.object(
            self.window.context_menu, "update_context_menu_state"
        ) as real:
            self.window.update_context_menu_state()
            real.assert_called_once_with()

        # Both stay window delegates (cross-module call sites).
        for name in (
            "build_context_menu_model",
            "update_context_menu_state",
        ):
            self.assertTrue(
                hasattr(type(self.window), name),
                f"MainWindow lost the pinned {name}",
            )

    def test_purge_ui_block_lives_in_its_own_controller(self):
        # A-01 seam 22: the purge/residuals UI block (the cleanup
        # dialog, the purge-backups dialog and the expander) joins
        # MaintenanceController. Only the string-resolved action entry
        # stays on the window; the other two are reached from inside
        # the block itself.
        from appector.ui.controllers.maintenance import (
            MaintenanceController,
        )

        self.assertIsInstance(
            self.window.maintenance, MaintenanceController
        )

        # The string-pinned delegate forwards to the controller.
        with patch.object(
            self.window.maintenance, "on_cleanup_residuals_clicked"
        ) as real:
            self.window.on_cleanup_residuals_clicked("button")
            real.assert_called_once_with("button")

        # The two internal builders left MainWindow.
        for name in (
            "on_show_purge_backups_clicked",
            "_build_purge_backup_expander",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.maintenance, name))

        # The add_window_action entry point stays a window delegate.
        self.assertTrue(
            hasattr(type(self.window), "on_cleanup_residuals_clicked")
        )

    def test_ui_state_module_holds_the_persisted_state(self):
        # A-01 seam 23: the persisted UI state (path, load, save,
        # restore) lives in appector/ui/ui_state.py. The window keeps
        # only save_ui_state — the grid controller calls it — and
        # reroutes its own init/restore/map call sites.
        from appector.ui.ui_state import UiState

        self.assertIsInstance(self.window.ui_state, UiState)
        self.assertIs(self.window.ui_state.window, self.window)

        # The cross-module save entry stays a window delegate.
        with patch.object(self.window.ui_state, "save_ui_state") as real:
            self.window.save_ui_state()
            real.assert_called_once_with()

        # The path/load/restore trio left MainWindow.
        for name in ("_ui_state_path", "load_ui_state", "restore_ui_state"):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.ui_state, name))

        # The save entry stays on the window.
        self.assertTrue(hasattr(type(self.window), "save_ui_state"))

    def test_self_update_region_lives_in_its_own_controller(self):
        # A-01 seam 24: the Appector self-update region joins
        # UpdatesController. Only the string-resolved action entry
        # stays on the window; the worker/result/response trio is
        # reached from inside the region itself.
        from appector.ui.controllers.updates import UpdatesController

        self.assertIsInstance(self.window.updates, UpdatesController)

        # The string-pinned delegate forwards to the controller.
        with patch.object(
            self.window.updates, "on_check_appector_updates"
        ) as real:
            self.window.on_check_appector_updates()
            real.assert_called_once_with()

        # The three internal handlers left MainWindow.
        for name in (
            "_check_appector_updates_worker",
            "_show_appector_update_result",
            "_on_appector_update_dialog_response",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still owns {name}",
            )
            self.assertTrue(hasattr(self.window.updates, name))

        # The add_window_action entry point stays a window delegate.
        self.assertTrue(
            hasattr(type(self.window), "on_check_appector_updates")
        )

    def test_chrome_builder_region_lives_in_its_own_controller(self):
        # A-01 seam 25: the static chrome builders (the CSS provider, the
        # "win" action group + accelerators, the sidebar, the context-menu
        # popovers) leave window.py, which is left as the composition root.
        from appector.ui.controllers.chrome import ChromeController

        self.assertIsInstance(self.window.chrome, ChromeController)

        for name in (
            "_setup_css",
            "_setup_actions",
            "_setup_context_menu",
            "_build_sidebar",
        ):
            self.assertFalse(
                hasattr(type(self.window), name),
                f"MainWindow still builds its own chrome: {name}",
            )
            self.assertTrue(hasattr(self.window.chrome, name.lstrip("_")))

        # The chrome itself is built exactly as before — on the window,
        # because the rest of the UI reaches those widgets there.
        self.assertIsNotNone(self.window.sidebar_revealer)
        self.assertIsNotNone(self.window.context_popover)
        self.assertIsNotNone(self.window.grid_context_popover)
        self.assertIsNotNone(self.window.action_group)
        for action_name in ("install", "refresh", "remove-marked"):
            attribute = f"action_{action_name.replace('-', '_')}"
            self.assertIsNotNone(
                getattr(self.window, attribute), f"missing {attribute}"
            )
        self.assertTrue(hasattr(self.window, "search_entry"))
        self.assertIn("all", self.window.scope_buttons)
        self.assertIn("APT", self.window.manager_filter_buttons)

        # The string-resolved callbacks must bind to the *window's*
        # handlers — resolved against the controller they would fall back
        # to "not implemented yet", and the action would silently do
        # nothing useful. The callbacks were bound during construction, so
        # the patch goes to the controller the window delegate calls.
        with patch.object(self.window.dialogs, "show_about_dialog") as about:
            self.window.action_about.activate(None)
            about.assert_called_once_with()
        with patch.object(
            self.window.updates, "on_check_updates_clicked"
        ) as check:
            self.window.action_check_updates.activate(None)
            # The delegate's optional button argument defaults to None.
            check.assert_called_once_with(None)

    def test_sidebar_mark_actions_reach_the_mark_controller(self):
        # The "Mark all" (+) and "Clear" buttons in the Selection group,
        # plus Ctrl+A / Ctrl+Shift+A, resolved "mark_all_visible" and
        # "clear_all_marks" on the window. Neither method existed, so all
        # of them only opened "not implemented yet".
        with patch.object(self.window.marks, "mark_all_visible") as mark_all:
            self.window.action_mark_all.activate(None)
            mark_all.assert_called_once_with()
        with patch.object(self.window.marks, "clear_all_marks") as clear:
            self.window.action_clear_marks.activate(None)
            clear.assert_called_once_with()

    def test_the_composition_root_keeps_only_delegates(self):
        # A-01 seam 26: the non-wiring residue has homes, so MainWindow is
        # left with controller instantiation, layout and thin delegates.
        from appector.ui.controllers.dialogs import DialogsController
        from appector.ui.controllers.flow import FlowController
        from appector.ui.controllers.scanning import ScanningController
        from appector.ui.controllers.scope import ScopeController
        from appector.ui.ui_state import UiState

        self.assertIsInstance(self.window.dialogs, DialogsController)
        self.assertIsInstance(self.window.flow_ui, FlowController)
        self.assertIsInstance(self.window.scanning, ScanningController)
        self.assertIsInstance(self.window.scope_filter, ScopeController)
        self.assertIsInstance(self.window.ui_state, UiState)

        # Every delegate forwards instead of owning the behaviour itself.
        with patch.object(self.window.dialogs, "show_toast") as toast:
            self.window.show_toast("hello")
            toast.assert_called_once_with("hello")
        with patch.object(self.window.scope_filter, "set_scope") as scope:
            self.window.set_scope("apps")
            scope.assert_called_once_with("apps")
        with patch.object(self.window.flow_ui, "_worker_failed") as failed:
            self.window._worker_failed("scan", "boom")
            failed.assert_called_once_with("scan", "boom")
        with patch.object(self.window.scanning, "_set_scanning") as scanning:
            self.window._set_scanning(True)
            scanning.assert_called_once_with(True)
        with patch.object(
            self.window.dialogs, "shorten_text", return_value="x"
        ) as short:
            self.assertEqual(self.window._shorten_text("y"), "x")
            short.assert_called_once_with("y", 2500)
        with patch.object(self.window.dialogs, "on_show_log_clicked") as log:
            self.window.on_show_log_clicked()
            log.assert_called_once_with(None)
        with patch.object(self.window.ui_state, "on_map_once") as mapped:
            self.window._on_map_once(self.window)
            mapped.assert_called_once()

    @staticmethod
    def _report(dialog):
        buffer_ = dialog._buffer
        return buffer_.get_text(
            buffer_.get_start_iter(), buffer_.get_end_iter(), False
        )


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class AboutDialogAndMenuTests(_MainWindowHarness, unittest.TestCase):
    """The Appector self-update check lives in About, not the menu."""

    def test_the_header_offers_storage_health_and_clean_up(self):
        # Quick access: both Tools destinations get a header button,
        # action-linked so they share the menu items' behaviour and
        # the shortcuts bound to the same actions.
        health = self.window.storage_health_button
        cleanup = self.window.cleanup_button

        self.assertEqual(health.get_action_name(), "win.storage-health")
        self.assertEqual(
            cleanup.get_action_name(), "win.clean-package-cache"
        )
        # Packed into the header's end cluster — the same box as the
        # main menu, not just constructed somewhere.
        self.assertIsNotNone(health.get_parent())
        self.assertIsNotNone(cleanup.get_parent())
        self.assertIs(
            health.get_parent(), self.window.primary_menu_btn.get_parent()
        )
        self.assertIs(
            cleanup.get_parent(), self.window.primary_menu_btn.get_parent()
        )
        self.assertTrue(health.get_visible())
        self.assertTrue(cleanup.get_visible())

        with patch.object(
            self.window.storage_health_page, "open"
        ) as health_open:
            self.window.activate_action("win.storage-health", None)
        health_open.assert_called_once()

        with patch.object(
            self.window.maintenance, "on_package_cleanup_clicked"
        ) as cleanup_open:
            self.window.activate_action("win.clean-package-cache", None)
        cleanup_open.assert_called_once()

    @classmethod
    def _menu_labels(cls, menu):
        labels = []
        for index in range(menu.get_n_items()):
            section = menu.get_item_link(index, "section")
            if section is not None:
                labels.extend(cls._menu_labels(section))
                continue
            submenu = menu.get_item_link(index, "submenu")
            if submenu is not None:
                label = menu.get_item_attribute_value(
                    index, "label", GLib.VariantType.new("s")
                )
                if label is not None:
                    labels.append(label.get_string())
                labels.extend(cls._menu_labels(submenu))
                continue
            label = menu.get_item_attribute_value(
                index, "label", GLib.VariantType.new("s")
            )
            if label is not None:
                labels.append(label.get_string())
        return labels

    @classmethod
    def _find_button(cls, root, label):
        if isinstance(root, Gtk.Button) and root.get_label() == label:
            return root
        child = root.get_first_child()
        while child is not None:
            found = cls._find_button(child, label)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    @classmethod
    def _find_by_icon(cls, root, icon_name):
        if (
            isinstance(root, Gtk.Button)
            and root.get_icon_name() == icon_name
        ):
            return root
        child = root.get_first_child()
        while child is not None:
            found = cls._find_by_icon(child, icon_name)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    @classmethod
    def _find_buttons_by_action(cls, root, actions):
        found = []
        if (
            isinstance(root, Gtk.Button)
            and root.get_action_name() in actions
        ):
            found.append(root)
        child = root.get_first_child()
        while child is not None:
            found.extend(cls._find_buttons_by_action(child, actions))
            child = child.get_next_sibling()
        return found

    def test_the_menu_no_longer_offers_the_appector_update_check(self):
        labels = self._menu_labels(
            self.window.primary_menu_btn.get_menu_model()
        )
        self.assertNotIn("Appector updates…", labels)
        # The installed-apps check stays where it was.
        self.assertIn("Installed app updates…", labels)

    def test_the_menu_has_no_installed_column_toggle(self):
        # The Installed column is always part of the main view now.
        labels = self._menu_labels(
            self.window.primary_menu_btn.get_menu_model()
        )
        self.assertNotIn("Show installed column", labels)
        self.assertFalse(hasattr(self.window, "show_installed_column"))

    def test_the_main_menu_is_compact_and_keeps_every_action(self):
        model = self.window.primary_menu_btn.get_menu_model()
        top_level = []
        submenus = {}

        def collect(menu):
            for index in range(menu.get_n_items()):
                section = menu.get_item_link(index, "section")
                if section is not None:
                    collect(section)
                    continue
                label = menu.get_item_attribute_value(
                    index, "label", GLib.VariantType.new("s")
                )
                if label is None:
                    continue
                name = label.get_string()
                submenu = menu.get_item_link(index, "submenu")
                if submenu is not None:
                    submenus[name] = submenu
                else:
                    top_level.append(name)

        collect(model)
        self.assertEqual(
            set(submenus), {"Export", "Backup", "Tools"}
        )
        self.assertEqual(
            set(top_level),
            {
                "Install apps…",
                "Installed app updates…",
                "Settings…",
                "About Appector",
                "Quit",
            },
        )
        labels = self._menu_labels(model)
        for expected in (
            "Install apps…",
            "Installed app updates…",
            "Export as CSV…",
            "Export as JSON…",
            "Create backup…",
            "Restore from backup…",
            "Refresh package sources…",
            "Clean up…",
            "Storage health…",
            "Enable APT repository…",
            "Activity Log",
            "Keyboard Shortcuts",
            "Settings…",
            "About Appector",
            "Quit",
        ):
            self.assertIn(expected, labels)

    def test_the_about_dialog_carries_the_update_check(self):
        with patch.object(self.window, "on_check_appector_updates") as check:
            dialog = self.window.dialogs.show_about_dialog()

            # present() attached the dialog to the window; its content
            # builds even though the harness never maps the window.
            self.assertIsNotNone(dialog.get_property("parent"))
            button = self._find_button(
                dialog, "Check for Appector updates…"
            )
            self.assertIsNotNone(button, "no update check in the About dialog")
            # Adw.HeaderBar supplies the dialog title; libadwaita adds
            # the one close control itself (sheet.close in the floating
            # sheet / window.close in a borderless window). Adding our
            # own beside it showed two close buttons.
            close_controls = self._find_buttons_by_action(
                dialog, ("window.close", "sheet.close")
            )
            self.assertEqual(
                len(close_controls), 1, "expected one framework close control"
            )
            self.assertIsNone(
                self._find_by_icon(dialog, "window-close-symbolic"),
                "dialog must not carry a hand-built close button",
            )

            with patch.object(dialog, "close") as close:
                button.emit("clicked")

            # The dialog closes first, then the check runs on the window
            # (the same path the old menu item used).
            close.assert_called_once_with()
            check.assert_called_once_with()

    @classmethod
    def _find_injected_back_button(cls, root):
        # Adw.HeaderBar can inject its own back button (an internal
        # AdwBackButton) unless show-back-button is turned off.
        if type(root).__name__ == "AdwBackButton":
            return root
        child = root.get_first_child()
        while child is not None:
            found = cls._find_injected_back_button(child)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    def test_the_about_dialog_suppresses_the_injected_back_button(self):
        dialog = self.window.dialogs.show_about_dialog()
        self.assertIsNone(self._find_injected_back_button(dialog))


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class DiffByKeyRebuildTests(_MainWindowHarness, unittest.TestCase):
    """A-04: the store rebuild diffs by key instead of replacing every row.

    A rescan of the same system must not churn GObjects or fire a model
    replacement: an unchanged row keeps its AppItem (so selection, scroll
    and focus survive), only a new key builds one, and a row whose entry
    changed is updated in place.
    """

    def _items(self):
        store = self.window.list_store
        return [store.get_item(i) for i in range(store.get_n_items())]

    def test_an_unchanged_rescan_reuses_every_item(self):
        apps = self._populate()
        before = self._items()
        self.assertEqual(len(before), 3)

        with patch(
            "appector.ui.controllers.scanning.AppItem", wraps=AppItem
        ) as ctor:
            self.window.populate_apps(list(apps))

        self.assertEqual(
            ctor.call_count, 0, "an unchanged rescan built new GObjects"
        )
        after = self._items()
        self.assertEqual(len(after), len(before))
        for old, new in zip(before, after, strict=True):
            self.assertIs(old, new)

    def test_a_changed_rescan_only_builds_the_new_rows(self):
        apps = self._populate()
        before = {app_key(item): item for item in self._items()}

        newer_vim = AppEntry(  # same key, newer version
            name="Vim",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="vim",
            version="2:9.2.0",
        )
        nano = AppEntry(
            name="Nano",
            manager="APT",
            source="Ubuntu 24.04",
            package_id="nano",
            version="7.2",
        )
        removed = apps[1]  # Browser leaves the store

        with patch(
            "appector.ui.controllers.scanning.AppItem", wraps=AppItem
        ) as ctor:
            self.window.populate_apps([apps[0], newer_vim, nano])

        self.assertEqual(
            ctor.call_count, 1, "only the new key should build an item"
        )
        after = {app_key(item): item for item in self._items()}
        self.assertNotIn(app_key(removed), after)
        self.assertIs(after[app_key(apps[0])], before[app_key(apps[0])])
        vim = after[app_key(newer_vim)]
        self.assertIs(vim, before[app_key(newer_vim)])
        self.assertEqual(vim.version, "2:9.2.0")

    def test_a_reused_item_tracks_the_mark_state(self):
        apps = self._populate()
        key = app_key(apps[0])
        item = self._items()[0]

        self.window.marked_keys.add(key)
        self.window.populate_apps(list(apps))
        marked_item = self._items()[0]
        self.assertIs(marked_item, item)
        self.assertTrue(marked_item.marked)
        self.assertEqual(marked_item.marked_label, "✓")

        self.window.marked_keys.discard(key)
        self.window.populate_apps(list(apps))
        unmarked_item = self._items()[0]
        self.assertIs(unmarked_item, item)
        self.assertFalse(unmarked_item.marked)
        self.assertEqual(unmarked_item.marked_label, "")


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


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class FlowGateAndContextMenuTests(_MainWindowHarness, unittest.TestCase):
    """CONCUR-1 gate reactions and the G-09 grid context menu.

    The coordinator must dim everything that *starts* work the moment a
    flow holds the gate, replay a refresh that was asked for while busy,
    and the grid view must open its own context popover with the item
    under the pointer.
    """

    START_ACTIONS = (
        "install",
        "cleanup_residuals",
        "check_updates",
        "check_appector_updates",
        "refresh",
    )

    def test_a_busy_flow_dims_every_action_that_starts_work(self):
        self._populate()
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)

        for name in self.START_ACTIONS:
            action = getattr(self.window, f"action_{name}")
            self.assertFalse(
                action.get_enabled(), f"win.{name} stayed enabled while busy"
            )
        self.assertFalse(self.window.reload_button.get_sensitive())

        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)

        for name in self.START_ACTIONS:
            action = getattr(self.window, f"action_{name}")
            self.assertTrue(
                action.get_enabled(), f"win.{name} stayed dark after release"
            )
        self.assertTrue(self.window.reload_button.get_sensitive())

    def test_remove_marked_is_dark_while_busy_even_with_removable_marks(self):
        # The sensitivity table says "remove" from the counts; the gate
        # ANDs on top, so a held flow wins over a full selection.
        apps = self._populate()
        self.window.selection.select_item(0, False)
        self.assertTrue(_wait_until(lambda: self.window.selected_count == 1))
        self.window.on_mark_clicked()
        self.assertTrue(self.window.action_remove_marked.get_enabled())

        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)
        self.assertFalse(self.window.action_remove_marked.get_enabled())
        self.assertFalse(self.window.remove_marked_button.get_sensitive())

        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)
        self.assertTrue(self.window.action_remove_marked.get_enabled())
        self.assertTrue(self.window.remove_marked_button.get_sensitive())
        self.assertEqual(len(apps), 3)

    def test_a_second_begin_is_refused_with_an_inline_toast(self):
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)

        with patch.object(self.window, "show_toast") as toast:
            self.assertIsNone(self.window.begin_flow("scan"))
        toast.assert_called_once()
        self.assertIn("removal", toast.call_args.args[0])

        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)

    def test_a_busy_gate_means_no_second_progress_dialog(self):
        # The acceptance rule is about real entry points, not just the
        # coordinator: a refused begin must not leave a modal behind.
        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)

        with (
            patch(
                "appector.ui.controllers.updates.TaskProgressDialog"
            ) as dialog,
            patch.object(self.window, "show_toast") as toast,
        ):
            self.window.updates.on_check_updates_clicked()

        dialog.assert_not_called()
        toast.assert_called_once()
        # The refused attempt must not disturb the flow that owns the gate.
        self.assertIs(self.window.coordinator.flow, flow)
        self.assertIsNone(self.window.coordinator.dialog)

        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)

    def test_a_real_flow_attaches_its_one_dialog_to_the_gate(self):
        # Every progress dialog is owned by the coordinator: it appears
        # with the flow and disappears when the gate opens again.
        with patch("appector.ui.controllers.updates.run_async"):
            self.window.updates.on_check_updates_clicked()

        flow = self.window.coordinator.flow
        self.assertIsNotNone(flow)
        dialog = self.window.coordinator.dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(self.window.coordinator.kind, "update check")

        # A second dialog for the same live flow is refused outright.
        with self.assertRaises(InvalidTransition):
            self.window.coordinator.attach_dialog(object())

        self.window._finish_flow(flow, "ok")
        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.assertIsNone(self.window.coordinator.dialog)
        self.assertFalse(self.window.coordinator.busy)

    def test_a_refresh_asked_while_busy_runs_after_the_gate_opens(self):
        # Finish handlers ask for a refresh before their dialog — and the
        # gate — is gone; the refresh must not be lost or start early.
        self._populate()
        started = self.run_async.call_count

        flow = self.window.begin_flow("removal")
        self.assertIsNotNone(flow)
        self.window.reload()

        self.assertTrue(self.window._pending_reload)
        self.assertEqual(self.run_async.call_count, started)

        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)

        self.assertFalse(self.window._pending_reload)
        self.assertEqual(self.run_async.call_count, started + 1)
        self.assertEqual(self.run_async.call_args.kwargs["name"], "scan")

    def test_right_click_on_the_grid_opens_the_grid_popover(self):
        # A popover is bound to one parent widget, so the grid needs its
        # own; the item under the pointer comes from the card chain
        # (G-09), because Gtk.GridView has no get_row_at_y.
        self._populate()
        self.window.grid_view_button.set_active(True)
        self.window.present()

        def _point_under_a_card():
            grid_alloc = self.window.grid_view.get_allocation()
            if not self.window.grid_view.get_mapped() or grid_alloc.width <= 0:
                # Unmapped cards carry a placeholder 6x6 allocation, so a
                # positive size alone would pass before the first frame.
                return None
            for widget in _descendants(self.window.grid_view):
                item = getattr(widget, "_app_item", None)
                if item is None:
                    continue
                alloc = widget.get_allocation()
                if alloc.width <= 0 or alloc.height <= 0:
                    continue
                # Allocations are parent-relative: walk up to the grid
                # view to get a point in its coordinate system.
                x, y = alloc.x, alloc.y
                node = widget.get_parent()
                while node is not None and node is not self.window.grid_view:
                    node_alloc = node.get_allocation()
                    x += node_alloc.x
                    y += node_alloc.y
                    node = node.get_parent()
                return item, x + alloc.width // 2, y + alloc.height // 2
            return None

        self.assertTrue(
            _wait_until(lambda: _point_under_a_card() is not None),
            "the grid never allocated a card",
        )
        item, x, y = _point_under_a_card()

        self.window.on_right_click_released(
            None, 1, x, y, view=self.window.grid_view
        )

        self.assertIs(self.window.context_item, item)
        self.assertTrue(self.window.grid_context_popover.get_visible())
        self.assertFalse(
            self.window.context_popover.get_visible(),
            "the column-view popover opened for a grid right-click",
        )
        menu = self.window.grid_context_popover.get_menu_model()
        self.assertIsNotNone(menu)
        self.assertGreater(menu.get_n_items(), 0)

    @staticmethod
    def _menu_labels(model):
        """The labels of a flat Gio.Menu (no sections or submenus)."""
        return [
            model.get_item_attribute_value(
                index, "label", GLib.VariantType.new("s")
            ).get_string()
            for index in range(model.get_n_items())
        ]

    def test_view_changelog_is_offered_only_behind_a_readable_flag(self):
        # N-12: the context menu carries the pane's door, but only
        # where there is a changelog to open — flag up, manager able.
        from appector.app_item import AppItem

        menu_controller = self.window.context_menu
        item = AppItem(
            AppEntry(
                name="Browser", manager="APT", source="stable",
                package_id="browser",
            )
        )
        self.window.context_item = item

        # Flag down: measured, nothing to read.
        self.assertIsNone(menu_controller._changelog_item())

        item.has_update = True
        self.assertIs(menu_controller._changelog_item(), item)
        labels = self._menu_labels(menu_controller.build_context_menu_model())
        self.assertIn("View Changelog", labels)
        self.assertIn("Details", labels)

        # Flag up but no changelog behind it (Snap): the door goes.
        item.manager = "Snap"
        self.assertIsNone(menu_controller._changelog_item())
        labels = self._menu_labels(menu_controller.build_context_menu_model())
        self.assertNotIn("View Changelog", labels)

        # The action follows the same gate when the state is refreshed.
        item.manager = "APT"
        menu_controller.update_context_menu_state()
        self.assertTrue(self.window.action_view_changelog.get_enabled())
        item.manager = "Snap"
        menu_controller.update_context_menu_state()
        self.assertFalse(self.window.action_view_changelog.get_enabled())

    def test_the_changelog_action_opens_the_pane_for_the_context_item(self):
        from appector.app_item import AppItem

        menu_controller = self.window.context_menu
        item = AppItem(
            AppEntry(
                name="Browser", manager="APT", source="stable",
                package_id="browser",
            )
        )
        item.has_update = True
        self.window.context_item = item

        with patch(
            "appector.ui.controllers.context_menu.show_changelog"
        ) as show:
            menu_controller.on_action_view_changelog(None, None)

        # The pane gets the flag's routing data: manager, id, and the
        # Flatpak scope/origin fields (empty for APT).
        show.assert_called_once_with(
            self.window, "APT", "browser", "", "stable"
        )

    def test_show_message_is_an_adw_alert(self):
        # G-09: one message-dialog species across the app.
        dialog = self.window.show_message("Something happened", "Details.")
        try:
            self.assertIsInstance(dialog, Adw.AlertDialog)
            self.assertEqual(dialog.get_heading(), "Something happened")
            self.assertEqual(dialog.get_body(), "Details.")
        finally:
            dialog.close()


if __name__ == "__main__":
    unittest.main()
