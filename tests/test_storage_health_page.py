"""Storage-health Tools page (§14 N-6).

Drives the real MainWindow: the menu action opens the stack page,
sections render with their states, and rows route into the flows that
already exist — never into a new transaction. The empty-state guard
is pinned too: filter churn must not yank the page away.

Needs ``gi`` and a display, so it skips headless like the other GUI
tests.
"""

import os
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from appector import storage_health
from appector.models import AppEntry

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    from appector.ui.controllers import storage_health_page
    from appector.ui.treemap import Treemap
    from appector.window import MainWindow

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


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


def _walk(widget):
    """Depth-first yield of every descendant widget (tests assert on trees)."""
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _walk(child)
        child = child.get_next_sibling()


def _rows(widget):
    return [
        item for item in _walk(widget)
        if isinstance(item, Adw.ActionRow)
    ]


def _labels(widget):
    return [item for item in _walk(widget) if isinstance(item, Gtk.Label)]


def _wait_until(predicate, timeout=3.0):
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        context.iteration(True)
    return predicate()


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class StorageHealthPageTests(unittest.TestCase):
    """The page through the real window, with collect() stubbed."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        patcher = patch.dict(
            os.environ, {"XDG_STATE_HOME": state_home.name}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = _application()
        # The startup scan never finishes; tests populate explicitly.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.async_mock = Mock(side_effect=_inline_async)
        async_patcher = patch.object(
            storage_health_page, "run_async", self.async_mock
        )
        async_patcher.start()
        self.addCleanup(async_patcher.stop)

        self.collect_mock = patch.object(
            storage_health, "collect", return_value=[]
        )
        self.collect = self.collect_mock.start()
        self.addCleanup(self.collect_mock.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        self.window.populate_apps(
            [], [], flow=self.window.coordinator.flow
        )
        self.page = self.window.storage_health_page

    def _destroy_window(self):
        pending = getattr(self.window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            self.window._search_debounce_id = None
        self.window.destroy()

    @staticmethod
    def _section(key, state, rows=(), summary="", message="", title=None):
        return storage_health.HealthSection(
            key=key,
            title=title or key,
            state=state,
            summary=summary,
            message=message,
            rows=tuple(rows),
        )

    # ------------------------------------------------------------------
    # Opening
    # ------------------------------------------------------------------

    def test_the_menu_action_opens_the_page_and_recollects(self):
        action = self.window.action_group.lookup_action("storage-health")
        self.assertIsNotNone(action)

        action.activate(None)
        self.assertEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )
        self.assertEqual(self.collect.call_count, 1)

        # Opening again is a fresh check, not a cached dashboard.
        action.activate(None)
        self.assertEqual(self.collect.call_count, 2)

    def test_while_collecting_the_page_shows_its_loading_state(self):
        # Capture run_async instead of running it, so the loading
        # state is observable before the result arrives.
        captured = {}

        def capture(task, on_done=None, on_error=None, *, name="task",
                    cancellable=None):
            captured["task"] = task
            captured["on_done"] = on_done

        with patch.object(storage_health_page, "run_async", capture):
            self.page.open()

        labels = [label.get_label() for label in _labels(self.page.page)]
        self.assertIn("Checking storage health…", labels)

        section = self._section(
            "biggest", "ok", summary="1.2 GB", title="Biggest applications"
        )
        captured["on_done"]([section])
        titles = [
            group.get_title()
            for group in _walk(self.page.page)
            if isinstance(group, Adw.PreferencesGroup)
        ]
        self.assertIn("Biggest applications", titles)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def test_sections_render_rows_summaries_and_states(self):
        row = storage_health.HealthRow(
            title="Browser",
            detail="APT · browser",
            meta="1.0 GB",
            action="details",
            target=object(),
        )
        sections = [
            self._section(
                "biggest", "ok", rows=[row], summary="4.9 GB total",
                title="Biggest applications",
            ),
            self._section(
                "leftovers", "empty", message="No leftover folders found.",
                title="Leftover folders",
            ),
            self._section(
                "flatpak-unused", "error", message="flatpak broke",
                title="Unused Flatpak runtimes",
            ),
        ]
        self.page.render(sections)

        rendered = _rows(self.page.page)
        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0].get_title(), "Browser")
        self.assertEqual(rendered[0].get_subtitle(), "APT · browser")
        self.assertTrue(rendered[0].get_activatable())

        group_titles = [
            group.get_title()
            for group in _walk(self.page.page)
            if isinstance(group, Adw.PreferencesGroup)
        ]
        self.assertEqual(
            group_titles,
            [
                "Biggest applications",
                "Leftover folders",
                "Unused Flatpak runtimes",
            ],
        )

        # The error block reads as an error, not as "nothing here".
        error_labels = [
            label for label in _labels(self.page.page)
            if label.get_label() == "flatpak broke"
        ]
        self.assertEqual(len(error_labels), 1)
        self.assertTrue(error_labels[0].has_css_class("error"))

    def test_informational_rows_are_not_activatable(self):
        row = storage_health.HealthRow(
            title="core22", detail="Revision 99 — disabled", action=""
        )
        self.page.render([self._section("snap", "ok", rows=[row])])

        rendered = _rows(self.page.page)
        self.assertEqual(len(rendered), 1)
        self.assertFalse(rendered[0].get_activatable())

    def test_a_block_with_measured_sizes_draws_the_size_treemap(self):
        # Roadmap §14 N-11: the block whose rows carry bytes (Biggest
        # applications) gets the chart above them; a block without
        # numbers renders exactly as it did before.
        sized = storage_health.HealthRow(
            title="Browser", detail="Flatpak · org.example.browser",
            meta="3.0 GB", action="details", target=object(),
            size=3_000_000_000,
        )
        unsized = storage_health.HealthRow(
            title="core22", detail="Revision 99 — disabled", action="",
        )
        self.page.render(
            [
                self._section(
                    "biggest", "ok", rows=[sized], summary="3.0 GB total",
                    title="Biggest applications",
                ),
                self._section("snap-disabled", "ok", rows=[unsized]),
            ]
        )

        charts = [
            widget
            for widget in _walk(self.page.page)
            if isinstance(widget, Treemap)
        ]
        self.assertEqual(len(charts), 1)
        self.assertEqual(charts[0].get_items(), (("Browser", 3_000_000_000),))

        # The charted block splits into header group → chart → rows
        # group (PreferencesGroup's internal list box would otherwise
        # put the rows first), and the rows themselves are untouched.
        wrapper = charts[0].get_parent()
        self.assertIsInstance(wrapper, Gtk.Box)
        header = wrapper.get_first_child()
        rows_group = charts[0].get_next_sibling()
        self.assertIsInstance(header, Adw.PreferencesGroup)
        self.assertEqual(header.get_title(), "Biggest applications")
        self.assertIsInstance(rows_group, Adw.PreferencesGroup)
        self.assertEqual(len(_rows(rows_group)), 1)
        walked = list(_walk(self.page.page))
        self.assertLess(
            walked.index(charts[0]), walked.index(_rows(rows_group)[0])
        )

    def test_a_failed_collect_renders_one_error_line(self):
        self.page._render_failed(RuntimeError("boom"))

        labels = [label.get_label() for label in _labels(self.page._content)]
        self.assertEqual(len(labels), 1)
        self.assertIn("boom", labels[0])
        self.assertIn("failed", labels[0])

    # ------------------------------------------------------------------
    # Routing — rows only open flows that already exist
    # ------------------------------------------------------------------

    def test_an_autoremove_row_returns_to_the_list_and_starts_the_flow(self):
        row = storage_health.HealthRow(
            title="orphan-a", action="autoremove", target="orphan-a"
        )
        self.page.render([self._section("autoremove", "ok", rows=[row])])
        self.window.main_stack.set_visible_child_name("health")

        with patch.object(
            self.window.maintenance, "on_autoremove_clicked"
        ) as flow:
            _rows(self.page.page)[0].emit("activated")

        flow.assert_called_once()
        # The dialog opens over the list page it belongs to.
        self.assertNotEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

    def test_a_snap_revision_row_returns_to_the_list_and_starts_n10(self):
        # Roadmap §14 N-10: the row this section used to render as a
        # dead end now opens the removal flow, with the snap's name as
        # the routing data.
        row = storage_health.HealthRow(
            title="core22", detail="Revision 99 — disabled",
            action="snap-disabled", target="core22",
        )
        self.page.render([self._section("snap-disabled", "ok", rows=[row])])
        self.window.main_stack.set_visible_child_name("health")

        with patch.object(
            self.window.maintenance, "on_snap_revisions_clicked"
        ) as flow:
            _rows(self.page.page)[0].emit("activated")

        flow.assert_called_once_with("core22")
        self.assertNotEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

    def test_a_details_row_stays_on_the_page_and_shows_the_window(self):
        target = AppEntry(
            name="Browser", manager="APT", source="local",
            package_id="browser",
        )
        row = storage_health.HealthRow(
            title="Browser", action="details", target=target
        )
        self.page.render([self._section("biggest", "ok", rows=[row])])
        self.window.main_stack.set_visible_child_name("health")

        with patch.object(storage_health_page, "DetailsWindow") as details:
            _rows(self.page.page)[0].emit("activated")

        details.assert_called_once_with(self.window, target)
        details.return_value.present.assert_called_once_with(self.window)
        self.assertEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

    def test_the_details_remove_button_works_from_storage_health(self):
        # The Remove button on a Storage Health-opened details window
        # was dead everywhere: the shared card set the in-progress flag
        # around the dispatch, tripping the flow's own guard.
        target = AppEntry(
            name="Browser", manager="APT", source="local",
            package_id="browser",
        )
        row = storage_health.HealthRow(
            title="Browser", action="details", target=target
        )
        self.page.render([self._section("biggest", "ok", rows=[row])])
        self.window.main_stack.set_visible_child_name("health")

        from appector.ui.details_window import DetailsWindow as RealDetails

        created = []

        def factory(parent, app):
            dialog = RealDetails(parent, app)
            created.append(dialog)
            return dialog

        with patch.object(
            storage_health_page, "DetailsWindow", side_effect=factory
        ), patch("appector.ui.details_window.run_async") as run_async:
            _rows(self.page.page)[0].emit("activated")

            self.assertEqual(len(created), 1, "no details window opened")
            dialog = created[0]
            self.addCleanup(dialog.force_close)
            self.assertIsNotNone(
                dialog.remove_button,
                "an APT app must offer Remove in details",
            )

            dialog.remove_button.emit("clicked")

            # The click reached the real flow: the preview worker is
            # scheduled and the button locks while it runs.
            run_async.assert_called_once()
            self.assertEqual(
                run_async.call_args.kwargs.get("name"),
                "details-apt-preview",
            )
            self.assertTrue(dialog._removal_in_progress)
            self.assertFalse(dialog.remove_button.get_sensitive())

    def test_a_duplicates_row_flips_the_existing_filter(self):
        row = storage_health.HealthRow(
            title="Browser", action="duplicates", target=None
        )
        self.page.render([self._section("duplicates", "ok", rows=[row])])
        self.window.main_stack.set_visible_child_name("health")

        _rows(self.page.page)[0].emit("activated")

        self.assertTrue(self.window.duplicates_only)
        self.assertTrue(self.window.duplicates_only_toggle.get_active())
        self.assertNotEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

    def test_leftovers_and_flatpak_rows_open_their_maintenance_flows(self):
        leftovers = storage_health.HealthRow(
            title="/home/u/.config/gone", action="leftovers"
        )
        flatpak = storage_health.HealthRow(
            title="org.foo.Bar/x86_64/stable", action="flatpak-unused"
        )
        self.page.render(
            [
                self._section("leftovers", "ok", rows=[leftovers]),
                self._section("flatpak-unused", "ok", rows=[flatpak]),
            ]
        )
        self.window.main_stack.set_visible_child_name("health")

        with patch.object(
            self.window.maintenance, "on_app_leftovers_clicked"
        ) as leftovers_flow, patch.object(
            self.window.maintenance, "on_flatpak_cleanup_clicked"
        ) as flatpak_flow:
            rendered = _rows(self.page.page)
            rendered[0].emit("activated")
            rendered[1].emit("activated")

        leftovers_flow.assert_called_once()
        flatpak_flow.assert_called_once()

    # ------------------------------------------------------------------
    # The guard: filter churn must not yank the page away
    # ------------------------------------------------------------------

    def test_the_empty_state_leaves_the_page_alone_until_it_closes(self):
        self.page.open()
        self.assertEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

        # Zero apps would normally flip the stack to "empty"…
        self.window.update_empty_state()
        self.assertEqual(
            self.window.main_stack.get_visible_child_name(), "health"
        )

        # …and closing corrects it, because the guard only applies
        # while the page owns the stack.
        self.page.close()
        self.assertEqual(
            self.window.main_stack.get_visible_child_name(), "empty"
        )


if __name__ == "__main__":
    unittest.main()
