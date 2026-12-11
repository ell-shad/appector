"""The scanning workflow (A-01 extraction).

Owns the refresh entry points and the list population the window kept
in its "Scanning" region: ``on_reload_clicked`` / ``reload`` (the
CONCUR-1 gate decides how a refresh starts), ``scan_worker``,
``populate_apps`` / ``rebuild_list`` (model + view) and the scan
banner. The window keeps the three pinned names as one-line delegates
and reaches the controller only through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk

from ...actions import app_key
from ...app_item import AppItem
from ...apt_metadata import enrich_apps_with_apt_metadata
from ...models import mark_duplicate_apps
from ...scanners import scan_all
from ..tasks import run_async


class ScanningController:
    """Runs scans and presents their results in the list."""

    def __init__(self, window):
        self.window = window

    def on_reload_clicked(self, button=None, gated=True):
        flow = None
        if gated:
            flow = self.window.begin_flow("scan")
            if flow is None:
                return

        if button:
            button.set_sensitive(False)

        self.window.reload_button.set_sensitive(False)
        self.window.window_title.set_subtitle("Scanning…")
        self.window._set_scanning(True)

        run_async(
            lambda: self.scan_worker(flow),
            on_error=lambda error: self.window._worker_failed("scan", error),
            name="scan",
        )

    def reload(self):
        """Refresh the list (CONCUR-1).

        - gate free: the scan becomes its own coordinator flow;
        - a *live* operation holds the gate: the refresh is remembered
          and runs the moment the gate opens (finish handlers ask for a
          refresh before their dialog — and therefore the gate — is
          gone);
        - only a finished operation's report is still on screen: a scan
          shows no window and mutates nothing, so it runs outside the
          gate instead of making the user dismiss a report first.
        """
        flow = self.window.coordinator.flow
        if flow is None:
            self.on_reload_clicked(self.window.reload_button)
        elif flow.terminal:
            self.on_reload_clicked(self.window.reload_button, gated=False)
        else:
            self.window._pending_reload = True

    def scan_worker(self, flow):
        result = scan_all()
        # U9/S11: attach the dpkg metadata the risk policy uses. The batched
        # query runs here, in the worker, not on the GTK thread.
        enrich_apps_with_apt_metadata(result.apps)
        GLib.idle_add(
            lambda: self.populate_apps(
                result.apps, result.source_status, flow=flow
            )
        )

    def populate_apps(self, apps, source_status=None, flow=None):
        if flow is not None:
            self.window._finish_flow(flow, "ok")
        self.window._set_scanning(False)

        # Keep the last per-source scan status for the UI (F6/U8).
        self.window.scan_source_status = list(source_status or [])
        present_keys = {app_key(app) for app in apps}
        # Prune staged marks only for sources that scanned successfully:
        # a transient snap list failure must not silently erase the user's
        # Snap marks (F6).
        failed_sources = {
            source.split(" ")[0]
            for source, status, _message in self.window.scan_source_status
            if status != "ok"
        }
        def _manager_failed(app):
            manager = str(getattr(app, "manager", ""))
            if manager == "Leftover":
                return "APT" in failed_sources
            return manager in failed_sources

        previously_marked = {
            key: app for key, app in (
                (app_key(app), app) for app in getattr(self.window, "current_apps", [])
            ) if key in self.window.marked_keys
        }
        self.window.marked_keys.intersection_update(
            present_keys
            | {
                key for key, app in previously_marked.items()
                if _manager_failed(app)
            }
        )
        self.window.save_marked_keys()

        self.window.current_apps = apps
        self.detect_duplicates()
        self.rebuild_list()

        self.window.window_title.set_subtitle(f"{len(apps)} apps detected")
        self.window.reload_button.set_sensitive(True)
        self._update_scan_banner()
        self.window.filtering.refresh_manager_chip_counts()
        if flow is not None:
            self.window._release_flow(flow)
        return False

    def rebuild_list(self):
        """Rebuild the list model without losing selection or scroll (U8).

        `Gio.ListStore.splice` swaps the whole model in one step instead of
        remove_all + append (no flicker, no empty state flash), then the
        previously selected entries are re-selected by identity and the
        scroll position is restored proportionally.
        """
        selected_keys = {app_key(item) for item in self.window.get_selected_items()}

        scroll_fractions = {}
        for view_name in ("column_scrolled", "grid_scrolled"):
            view = getattr(self.window, view_name, None)
            if view is None:
                continue
            try:
                adjustment = view.get_vadjustment()
                upper = adjustment.get_upper()
                if upper > 0:
                    scroll_fractions[view_name] = adjustment.get_value() / upper
            except Exception:
                continue

        items = []
        for app in self.window.current_apps:
            item = AppItem(app)
            key = app_key(app)

            if key in self.window.marked_keys:
                item.marked = True
                item.marked_label = "✓"

            items.append(item)

        try:
            self.window.list_store.splice(0, self.window.list_store.get_n_items(), items)
        except (AttributeError, TypeError):
            # Very old libadwaita stacks: fall back to the clear rebuild.
            self.window.list_store.remove_all()
            for item in items:
                self.window.list_store.append(item)

        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

        # Restore selection by identity: positions changed with the model.
        if selected_keys:
            for position in range(self.window.sort_model.get_n_items()):
                item = self.window.sort_model.get_item(position)
                if item is not None and app_key(item) in selected_keys:
                    try:
                        self.window.selection.select_item(position, False)
                    except Exception:
                        break

        if scroll_fractions:

            def _restore_scroll():
                for view_name, fraction in scroll_fractions.items():
                    view = getattr(self.window, view_name, None)
                    if view is None:
                        continue
                    try:
                        adjustment = view.get_vadjustment()
                        adjustment.set_value(fraction * adjustment.get_upper())
                    except Exception:
                        continue
                return False

            GLib.idle_add(_restore_scroll)

        self.window.marks.update_marked_ui()
        self.window.selection_ui.update_selection_ui()

    def detect_duplicates(self):
        mark_duplicate_apps(self.window.current_apps)

    def _update_scan_banner(self):
        """F6/U8: surface per-source scan problems instead of a short count."""
        banner = getattr(self.window, "scan_banner", None)
        if banner is None:
            return
        statuses = getattr(self.window, "scan_source_status", [])
        failed = [source for source, status, _m in statuses if status == "failed"]
        missing = [source for source, status, _m in statuses
                   if status == "tool-missing"]
        if not failed and not missing:
            banner.set_revealed(False)
            return
        parts = []
        if failed:
            parts.append("failed: " + ", ".join(failed))
        if missing:
            parts.append("not installed: " + ", ".join(missing))
        banner.set_title(
            "Some sources could not be scanned ("
            + "; ".join(parts)
            + ")."
        )
        banner.set_revealed(True)

    def on_scan_banner_details(self, *_args):
        statuses = getattr(self.window, "scan_source_status", [])
        if not statuses:
            return
        lines = []
        for source, status, message in statuses:
            if status == "ok":
                continue
            label = {
                "failed": "failed",
                "tool-missing": "not installed",
            }.get(status, status)
            detail = f"\n• {source}: {label}"
            if message:
                detail += f"\n  {message}"
            lines.append(detail)
        self.window.show_message(
            "Scan report",
            "Every source reports how it went:\n" + "\n".join(lines),
            Gtk.MessageType.WARNING,
        )
