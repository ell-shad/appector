"""Scope-filter region (A-01 extraction).

The window used to spread this over four methods: the sidebar scope
toggle, the scope-derived visibility booleans, the predicate mirror
marks are checked against, and the marked-entry cleanup for entries
the scope hides. It lives here now (R2 of the Phase 5 plan); the
window keeps a thin ``set_scope`` delegate (the switchboard lives
here) and the pinned ``on_remove_marked_clicked`` delegate
and reaches the controller only through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk

from ...actions import app_key


class ScopeController:
    """Owns what the sidebar scope selector hides."""

    def __init__(self, window):
        self.window = window


    def set_scope(self, scope):
        """Switch the sidebar scope selector, keeping state consistent."""
        window = self.window
        if scope not in ("all", "apps", "system"):
            return
        if scope == window.scope:
            return

        window.scope = scope
        self._sync_legacy_scope_flags()
        hidden_count = self._unmark_hidden_advanced_items()

        if hidden_count:
            window.show_toast(
                f"{hidden_count} marked item(s) hidden by the scope filter "
                "were unmarked"
            )

        button = getattr(window, "scope_buttons", {}).get(scope)
        if button is not None and not button.get_active():
            button.set_active(True)

    def on_scope_toggled(self, button, scope):
        if not button.get_active():
            return
        self.set_scope(scope)
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
        self.window.update_empty_state()

    def _sync_legacy_scope_flags(self):
        """Keep the scope-derived visibility booleans consistent.

        `filter_func` decides visibility directly from `self.window.scope`. These
        flags mirror that decision so other helpers (marked-entry cleanup,
        leftover selection state) stay consistent with what is on screen.
        """
        scope = self.window.scope
        self.window.show_advanced_apps = scope in {"all", "system"}
        self.window.hide_basic_apps = scope == "system"
        self.window.show_leftovers = scope in {"all", "system"}

    def _entry_hidden_by_advanced_options(self, app):
        """Whether the scope selector hides this entry.

        Mirrors the scope branch of `filter_func` exactly, so marks are only
        cleared for entries that actually disappear from the list.
        """
        is_advanced = self.window.filtering._is_advanced_item(app)
        scope = getattr(self.window, "scope", "all")

        if scope == "apps":
            return is_advanced
        if scope == "system":
            return not is_advanced
        return False

    def _unmark_hidden_advanced_items(self):
        """Drop marks for entries the scope filter now hides.

        Returns the number of marks that were cleared so callers can tell the
        user why their selection changed.
        """
        hidden_keys = {
            app_key(app)
            for app in self.window.current_apps
            if self._entry_hidden_by_advanced_options(app)
        }

        removed = len(self.window.marked_keys & hidden_keys)

        if removed:
            self.window.marked_keys.difference_update(hidden_keys)
            self.window.save_marked_keys()

        return removed

