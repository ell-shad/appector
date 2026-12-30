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
from ...scanners import scan_all_incremental, save_scan_cache, load_scan_cache
from ..tasks import run_async


class ScanningController:
    """Runs scans and presents their results in the list."""

    def __init__(self, window):
        self.window = window
        # The problem set the user dismissed — ``(failed, missing)``,
        # both sorted tuples of source names, or None when nothing was
        # dismissed. Kept on the controller (the window is not built yet
        # when ui.json is restored) and persisted by UiState, so the
        # same warning does not return on the next launch.
        self.scan_banner_dismissed = None

    def try_load_cache(self):
        """Try to load cached scan results for instant startup display.

        Returns ``(apps, source_status)`` or ``None`` if no valid cache.
        """
        return load_scan_cache()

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
        self._set_scanning(True)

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
        """Run all scanners concurrently and emit results incrementally.

        Each source's results are pushed to the UI as soon as its scanner
        finishes (roadmap 5.2). After all sources complete, a final call
        finalizes marks, duplicates, and the flow gate.
        """
        all_apps = []
        all_status = []

        for _source, apps, status in scan_all_incremental():
            all_apps.extend(apps)
            all_status.append(status)
            GLib.idle_add(
                lambda s=apps, st=status: self.populate_apps(
                    s, st, flow=None, incremental=True
                )
            )

        # U9/S11: attach the dpkg metadata the risk policy uses. The batched
        # query runs here, in the worker, not on the GTK thread.
        enrich_apps_with_apt_metadata(all_apps)

        # Persist scan results to cache for fast startup (roadmap 5.3).
        save_scan_cache(all_apps, all_status)

        # Final call: full replacement with mark pruning, duplicate
        # detection, flow finish, and gate release.
        GLib.idle_add(
            lambda: self.populate_apps(
                all_apps, all_status, flow=flow, incremental=False
            )
        )

    def _set_scanning(self, scanning):
        """Show the header spinner only for the duration of a scan."""
        window = self.window
        window._scanning = bool(scanning)
        spinner = getattr(window, "scan_spinner", None)
        if spinner is None:
            return

        if scanning:
            spinner.set_visible(True)
            spinner.start()
        else:
            spinner.stop()
            spinner.set_visible(False)

    def populate_apps(self, apps, source_status=None, flow=None, incremental=False):
        if flow is not None:
            self.window._finish_flow(flow, "ok")
        if not incremental:
            self._set_scanning(False)

        # Keep the last per-source scan status for the UI (F6/U8).
        # If incremental, append each source's status tuple; otherwise
        # replace the whole list with the final result.
        if self.window.scan_source_status is None:
            self.window.scan_source_status = []
        if incremental:
            # source_status is a single (source, status, message) tuple
            self.window.scan_source_status.append(source_status)
        else:
            self.window.scan_source_status = list(source_status or [])
        present_keys = {app_key(app) for app in apps}
        # Prune staged marks only for sources that scanned successfully:
        # a transient snap list failure must not silently erase the user's
        # Snap marks (F6). Only done on the final (non-incremental) call.
        if not incremental:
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

        if incremental:
            # Key alone is not identity here: one package can carry several
            # launcher rows (an office suite), and the merge must keep each of
            # them instead of collapsing to the first. Identity is the tuple
            # (key, details, exec_name) — the same key but different rows
            # (e.g. different desktop files) are distinct.
            present = {
                (app_key(app), str(getattr(app, "details", "")),
                 str(getattr(app, "exec_name", "")))
                for app in self.window.current_apps
            }
            for app in apps:
                identity = (
                    app_key(app), str(getattr(app, "details", "")),
                    str(getattr(app, "exec_name", "")),
                )
                if identity not in present:
                    self.window.current_apps.append(app)
                    present.add(identity)
        else:
            self.window.current_apps = apps
            self.detect_duplicates()
        self.rebuild_list()

        self.window.window_title.set_subtitle(f"{len(self.window.current_apps)} apps detected")
        self.window.reload_button.set_sensitive(True)
        self._update_scan_banner()
        self.window.filtering.refresh_manager_chip_counts()
        # Phase 2: the first completed scan is what arms the background
        # update check — never at startup-block, and later scans must not
        # postpone a check that is already due (the controller decides).
        self.window.auto_updates.on_scan_complete()
        self.window.auto_backup.on_scan_complete()
        if flow is not None:
            self.window._release_flow(flow)
        return False

    def rebuild_list(self):
        """Rebuild the list model without losing selection or scroll (U8).

        A-04: the rebuild diffs by key — a row whose key is still present
        keeps its AppItem, refreshed in place, and the model is only
        replaced when the key sequence really changed. When a splice is
        needed, `Gio.ListStore.splice` swaps the model in one step instead
        of remove_all + append (no flicker, no empty state flash); then
        the previously selected entries are re-selected by identity and
        the scroll position is restored proportionally.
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

        # A-04: diff by key. A row whose key is still present keeps its
        # AppItem (refreshed in place), so an unchanged rescan neither
        # churns GObjects nor replaces the model — selection, scroll and
        # focus simply survive. Only a new key builds an item, and the
        # splice below only happens when the key sequence really changed.
        store = self.window.list_store
        existing = {}
        previous_keys = []
        for position in range(store.get_n_items()):
            item = store.get_item(position)
            key = app_key(item)
            previous_keys.append(key)
            # A list per key, not one item: duplicate keys must each keep
            # their own row instead of sharing one GObject.
            existing.setdefault(key, []).append(item)

        items = []
        for app in self.window.current_apps:
            key = app_key(app)
            candidates = existing.get(key)
            item = candidates.pop(0) if candidates else None
            if item is None:
                item = AppItem(app)
            else:
                item.update_from(app)

            marked = key in self.window.marked_keys
            item.marked = marked
            item.marked_label = "✓" if marked else ""

            items.append(item)

        new_keys = [app_key(item) for item in items]
        if new_keys != previous_keys:
            try:
                store.splice(0, store.get_n_items(), items)
            except (AttributeError, TypeError):
                # Very old libadwaita stacks: fall back to the clear rebuild.
                store.remove_all()
                for item in items:
                    store.append(item)
        # Same keys in the same order: the property updates above are the
        # whole rebuild, and the model is left alone.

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

    @staticmethod
    def _scan_problems(statuses):
        """The signature of what is wrong: ``(failed, missing)``, sorted.

        Compared instead of the rendered message: sources are scanned in
        parallel and reported in completion order, so the same problem
        set can render in a different order (with different messages) on
        the next run — an exact-string match would then bring back a
        warning the user already dismissed.
        """
        failed = sorted(
            source for source, status, _m in statuses if status == "failed"
        )
        missing = sorted(
            source for source, status, _m in statuses
            if status == "tool-missing"
        )
        # Tuples, not lists: the restored dismissal comes back as
        # tuples and must compare equal to the recomputed one.
        return (tuple(failed), tuple(missing))

    def _update_scan_banner(self):
        """F6/U8: surface per-source scan problems instead of a short count."""
        banner = getattr(self.window, "scan_banner", None)
        if banner is None:
            return
        statuses = getattr(self.window, "scan_source_status", []) or []
        failed, missing = self._scan_problems(statuses)
        if not failed and not missing:
            banner.set_revealed(False)
            # A scan that really ran and found nothing wrong starts a
            # clean slate. An empty status list carries no information
            # (a window built before any scan), and must not forget what
            # the user dismissed.
            if statuses:
                self.scan_banner_dismissed = None
            return
        if (failed, missing) == self.scan_banner_dismissed:
            # The user dismissed exactly this problem set: a refresh —
            # or any operation that rescans — must not bring back what
            # they already put away. A *different* problem set still
            # shows; that is news.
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

    def dismiss_scan_banner(self, *_args):
        """Hide the scan banner until its problem set changes.

        AdwBanner offers no close button, so the window's overlay close
        button calls this. The dismissed problem set is remembered (and persisted by
        UiState) so neither a refresh, a later operation nor the next
        launch repeats it, while a changed problem set — a source that
        starts failing, a tool that goes missing — shows again.
        """
        banner = getattr(self.window, "scan_banner", None)
        if banner is None:
            return
        failed, missing = self._scan_problems(
            getattr(self.window, "scan_source_status", []) or []
        )
        if not failed and not missing:
            return  # nothing on screen to dismiss
        self.scan_banner_dismissed = (failed, missing)
        banner.set_revealed(False)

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
