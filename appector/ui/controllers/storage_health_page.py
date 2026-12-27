"""Storage-health Tools page (§14 N-6).

The dashboard half of N-6: a third ``main_stack`` page that renders
the sections ``storage_health.collect`` produced and routes each row
back into the flow that already owns it — the details window, the
leftover selector, the Flatpak cleanup, the autoremove confirmation,
the duplicates filter. The page never removes anything itself and
never builds a transaction; a row only chooses which existing dialog
opens.

Measurement runs off-thread through ``run_async`` and every open
re-collects, so the page is a dashboard, not a cache: a source that
broke since the last look shows up as its own error block instead of
taking the page down. Sections arrive fully formed, so rendering is
a dumb fold over them — states, summaries and capped rows are the
policy layer's business (``storage_health``).

Since N-11 the block whose rows carry measured bytes (Biggest
applications) also draws a size treemap between its header and its
rows — ``ui.treemap``: one rectangle per app, area proportional to
size, so the page answers "what eats my 40 GB" at a glance.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from ... import storage_health
from ..details_window import DetailsWindow
from ..tasks import run_async
from ..treemap import Treemap


class StorageHealthPageController:
    """Builds, fills and routes the storage-health page."""

    def __init__(self, window):
        self.window = window
        self.page = None
        self._content = None

    def build(self):
        """The page widget; the window adds it to the stack as "health"."""
        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.page.append(self._build_top_bar())

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        self._content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18
        )
        self._content.set_margin_top(9)
        self._content.set_margin_bottom(24)
        self._content.set_margin_start(18)
        self._content.set_margin_end(18)
        scrolled.set_child(self._content)

        self.page.append(scrolled)
        return self.page

    def _build_top_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        bar.set_margin_top(9)
        bar.set_margin_bottom(3)
        bar.set_margin_start(12)
        bar.set_margin_end(12)

        back = Gtk.Button(icon_name="go-previous-symbolic")
        back.set_tooltip_text("Back to apps")
        back.set_valign(Gtk.Align.CENTER)
        back.connect("clicked", self.close)

        title = Gtk.Label(label="Storage health", xalign=0, hexpand=True)
        title.add_css_class("heading")

        refresh = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh.set_tooltip_text("Check again")
        refresh.set_valign(Gtk.Align.CENTER)
        refresh.connect("clicked", self.open)

        bar.append(back)
        bar.append(title)
        bar.append(refresh)
        return bar

    # ------------------------------------------------------------------
    # Showing and leaving
    # ------------------------------------------------------------------

    def open(self, *args):
        """Show the page and re-collect every section off-thread."""
        if self.page is None:
            return

        self.window.main_stack.set_visible_child_name("health")
        self._show_loading()
        run_async(
            lambda: storage_health.collect(
                list(getattr(self.window, "current_apps", []) or [])
            ),
            on_done=self.render,
            on_error=self._render_failed,
            name="storage-health",
        )

    def close(self, *args):
        """Back to the list; the empty state corrects the page if needed."""
        if self.page is None:
            return

        self.window.main_stack.set_visible_child_name("list")
        # The guard in update_empty_state keeps filter churn off this
        # page, so it runs for real only once the stack has moved back.
        self.window.empty_state.update_empty_state()

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _show_loading(self):
        self._clear_content()

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)

        spinner = Gtk.Spinner()
        spinner.start()
        label = Gtk.Label(label="Checking storage health…")
        label.add_css_class("dim-label")

        box.append(spinner)
        box.append(label)
        self._content.append(box)

    def render(self, sections):
        """Fill the page with the collected sections (main thread)."""
        if self._content is None:
            return False

        self._clear_content()
        for section in sections:
            self._content.append(self._section_widget(section))
        return False

    def _render_failed(self, error):
        """collect() itself failed — one message, never a bare page."""
        if self._content is None:
            return False

        self._clear_content()
        label = Gtk.Label(
            label=f"The storage-health check failed: {error}",
            xalign=0,
        )
        label.set_wrap(True)
        label.add_css_class("error")
        self._content.append(label)
        return False

    def _clear_content(self):
        child = self._content.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            self._content.remove(child)
            child = following

    def _section_widget(self, section):
        """One block: title plus rows, or title plus the state's line."""
        if section.state == "ok":
            # N-11: a block whose rows carry measured bytes gets the
            # size chart between its header and its rows (today:
            # Biggest applications). PreferencesGroup keeps rows in an
            # internal list box that always precedes appended widgets,
            # so the charted block splits into a header group and a
            # rows group with the chart in between; an uncharted block
            # stays the single group it always was.
            chart = self._chart_widget(section)
            if chart is None:
                group = Adw.PreferencesGroup()
                group.set_title(section.title)
                if section.summary:
                    group.set_description(section.summary)
                for health_row in section.rows:
                    group.add(self._row_widget(health_row))
                return group

            wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
            header = Adw.PreferencesGroup()
            header.set_title(section.title)
            if section.summary:
                header.set_description(section.summary)
            rows_group = Adw.PreferencesGroup()
            for health_row in section.rows:
                rows_group.add(self._row_widget(health_row))
            wrapper.append(header)
            wrapper.append(chart)
            wrapper.append(rows_group)
            return wrapper

        group = Adw.PreferencesGroup()
        group.set_title(section.title)

        if section.state == "error":
            # Errors get their own line in the error colour; burying
            # them in the dim description would read as "nothing here".
            label = Gtk.Label(
                label=section.message or "The check failed.", xalign=0
            )
            label.set_wrap(True)
            label.add_css_class("error")
            group.add(label)
            return group

        # empty / unavailable: one dim line, no rows.
        group.set_description(section.message)
        return group

    def _chart_widget(self, section):
        """The size treemap between a block's header and its rows
        (roadmap §14 N-11).

        Data-driven: any block whose rows carry measured bytes gets
        the chart (today: Biggest applications), and one whose sizes
        never came back renders exactly as it did before — the chart
        is decoration on top of the rows, never a second source of
        truth.
        """
        items = [
            (row.title, row.size)
            for row in section.rows
            if getattr(row, "size", 0) > 0
        ]
        if not items:
            return None
        treemap = Treemap(items)
        return treemap

    def _row_widget(self, health_row):
        row = Adw.ActionRow()
        row.set_title(health_row.title)
        if health_row.detail:
            row.set_subtitle(health_row.detail)
        if health_row.meta:
            suffix = Gtk.Label(label=health_row.meta)
            suffix.add_css_class("dim-label")
            row.add_suffix(suffix)

        if health_row.action:
            row.set_activatable(True)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", self._on_row_activated, health_row)
        else:
            # Informational: measured, nothing to open.
            row.set_activatable(False)
        return row

    # ------------------------------------------------------------------
    # Routing — rows only ever open flows that already exist
    # ------------------------------------------------------------------

    def _on_row_activated(self, _row, health_row):
        action = str(health_row.action or "")

        if action == "details":
            # Inspection stays on top of the dashboard; it is not a flow.
            details_window = DetailsWindow(self.window, health_row.target)
            details_window.present(self.window)
            return

        # Everything else belongs to the list page: leave first, so its
        # dialog opens over the list it came from.
        self.close()

        if action == "leftovers":
            self.window.maintenance.on_app_leftovers_clicked()
        elif action == "flatpak-unused":
            self.window.maintenance.on_flatpak_cleanup_clicked()
        elif action == "autoremove":
            self.window.maintenance.on_autoremove_clicked()
        elif action == "snap-disabled":
            # N-10: the row opens the flow that can remove what this
            # section only measures.
            self.window.maintenance.on_snap_revisions_clicked(
                health_row.target
            )
        elif action == "duplicates":
            toggle = getattr(self.window, "duplicates_only_toggle", None)
            if toggle is not None:
                # The toggled handler flips the filter itself.
                toggle.set_active(True)
            else:
                self.window.duplicates_only = True
                self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
                self.window.update_empty_state()
