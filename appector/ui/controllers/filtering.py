"""Filtering + sorting state and handlers (A-01 extraction).

The window used to spread this over nine methods: the list predicate
(`filter_func`, deciding visibility from scope, marked-only,
duplicates, manager chips and the search text — all window-owned
state it reads through ``self.window``), the focus helper the
bulk-marking actions consult, the debounced search handler, the three
filter toggles, the manager chip counts, and the column-view sorter
hook. It lives here now (R2 of the Phase 5 plan); the window wires
its widgets to it and keeps the state itself.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import GLib, Gtk

from ...app_item import AppItem


class FilteringController:
    """Owns the list's filtering + sorting decisions end to end."""

    def __init__(self, window):
        self.window = window


    def _is_advanced_item(self, item):
        """Leftovers and non-GUI entries are 'system' items for filtering."""
        return (
            getattr(item, "manager", "") == "Leftover"
            or not getattr(item, "is_gui_app", True)
        )

    def filter_func(self, item, user_data=None):
        if not isinstance(item, AppItem):
            return False

        scope = getattr(self.window, "scope", "all")
        is_advanced = self._is_advanced_item(item)

        if scope == "apps" and is_advanced:
            return False
        if scope == "system" and not is_advanced:
            return False

        if self.window.marked_only and not getattr(item, "marked", False):
            return False

        if self.window.duplicates_only and not getattr(item, "is_duplicate", False):
            return False

        # Phase 2 (R2 step 5): the "Has updates" chip narrows to the
        # (manager, package_id) pairs the last update check reported.
        if getattr(self.window, "updates_only", False) and not getattr(
            item, "has_update", False
        ):
            return False

        # U9: manager filter chips (APT / Snap / Flatpak / AppImage /
        # Manual / Leftover). An empty selection shows every manager.
        active_managers = getattr(self.window, "active_manager_filters", None)
        if active_managers:
            if str(getattr(item, "manager", "")) not in active_managers:
                return False

        if self.window.search_text:
            haystack = f"{item.name} {item.source} {item.manager} {item.package_id}".lower()
            if self.window.search_text.lower() not in haystack:
                return False

        return True

    def _focus_is_editable(self):
        """True when keyboard focus sits in a text entry (U5)."""
        try:
            focus = self.window.get_focus()
        except Exception:
            return False
        try:
            return isinstance(focus, Gtk.Editable)
        except Exception:
            return False

    def on_search_changed(self, entry):
        """U8: debounce the refilter so typing stays smooth on long lists."""
        self.window.search_text = entry.get_text().strip()

        pending = getattr(self.window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)

        def apply_filter():
            self.window._search_debounce_id = None
            self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
            return False

        self.window._search_debounce_id = GLib.timeout_add(250, apply_filter)

    def on_marked_only_toggled(self, button):
        self.window.marked_only = button.get_active()
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

    def on_duplicates_only_toggled(self, button):
        self.window.duplicates_only = button.get_active()
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

    def on_updates_only_toggled(self, button):
        """Phase 2 (R2 step 5): keep only the rows the check flagged."""
        self.window.updates_only = button.get_active()
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

    def on_manager_filter_toggled(self, button, manager):
        """U9: a manager chip filters the list to that package source."""
        if button.get_active():
            self.window.active_manager_filters.add(manager)
        else:
            self.window.active_manager_filters.discard(manager)
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
        self.window.update_empty_state()

    def refresh_manager_chip_counts(self):
        """U9: keep the chip labels in sync with the scanned list."""
        counts = {}
        for app in getattr(self.window, "current_apps", []):
            manager = str(getattr(app, "manager", "") or "?")
            counts[manager] = counts.get(manager, 0) + 1
        for manager, chip in getattr(
            self.window, "manager_filter_buttons", {}
        ).items():
            try:
                chip.set_label(f"{manager} ({counts.get(manager, 0)})")
                chip.set_sensitive(counts.get(manager, 0) > 0)
            except Exception:
                continue

    # ------------------------------------------------------------
    # Sorting
    # ------------------------------------------------------------

    def on_sorter_changed(self, column_view, param):
        self.window.sort_model.set_sorter(column_view.get_sorter())

