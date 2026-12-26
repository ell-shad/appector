"""Empty-state and count-label region (A-01 extraction).

Owns the pieces that keep the visible-count label, the empty page and
the filter chips in sync: the filter-model observer (debounced through
the GLib idle), the count label, the idle recompute and the
clear-filters button handler.

The window keeps two one-line delegates — the residuals-pinned
``on_filter_items_changed`` (the filter-model connect) and
``update_empty_state`` (the filtering and scope controllers refresh
through it) — and reaches everything else through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk


class EmptyStateController:
    """Keeps the count label and the empty page in sync with filters."""

    def __init__(self, window):
        self.window = window

    def on_filter_items_changed(self, *args):
        if getattr(self.window, "_empty_state_pending", False):
            return

        self.window._empty_state_pending = True
        GLib.idle_add(self._update_empty_state_idle)

    def _update_count_label(self, visible_count):
        """Show the on-screen item count next to the refresh button."""
        if not hasattr(self.window, "count_label"):
            return

        total = len(getattr(self.window, "current_apps", []) or [])
        if visible_count == total:
            text = f"{total} item{'' if total == 1 else 's'}"
        else:
            text = f"{visible_count} of {total}"
        self.window.count_label.set_label(text)

    def _update_empty_state_idle(self):
        self.window._empty_state_pending = False

        try:
            self.update_empty_state()
        except Exception:
            pass

        return False

    def update_empty_state(self):
        if not hasattr(self.window, "main_stack") or not hasattr(self.window, "empty_page"):
            return

        try:
            visible_count = self.window.filter_model.get_n_items()
        except Exception:
            return

        self._update_count_label(visible_count)

        # The storage-health page owns the stack while it is open;
        # filter churn underneath it must not yank it away. Leaving the
        # page runs this again with the stack already back on "list".
        if self.window.main_stack.get_visible_child_name() == "health":
            return

        if visible_count > 0:
            self.window.main_stack.set_visible_child_name("list")
            return

        title = "No apps found"
        description = "Try changing your search or filters."

        if getattr(self.window, "search_text", ""):
            title = "No results"
            # U7: the description is parsed as Pango markup, so the search
            # text must be escaped (& or <x> produced warnings and a blank
            # description).
            description = (
                f"No apps match "
                f"“{GLib.markup_escape_text(self.window.search_text)}”."
            )

        elif getattr(self.window, "marked_only", False):
            title = "No marked apps"
            description = "Mark apps to see them here."

        elif getattr(self.window, "duplicates_only", False):
            title = "No duplicates found"
            description = "Your installed apps do not appear to have duplicates."

        elif getattr(self.window, "scope", "all") == "system" and not getattr(
            self.window, "show_leftovers", False
        ):
            title = "No system items found"
            description = (
                "No runtimes, components, or leftover APT configurations were "
                "detected."
            )

        elif getattr(self.window, "scope", "all") == "apps":
            title = "No applications found"
            description = "No installed applications match the current filters."

        self.window.empty_page.set_title(title)
        self.window.empty_page.set_description(description)

        # Offer a way out only when a filter is actually narrowing the list.
        can_clear = bool(
            getattr(self.window, "search_text", "")
            or getattr(self.window, "marked_only", False)
            or getattr(self.window, "duplicates_only", False)
            or getattr(self.window, "updates_only", False)
            or getattr(self.window, "scope", "all") != "all"
        )
        if hasattr(self.window, "clear_filters_button"):
            self.window.clear_filters_button.set_visible(can_clear)

        self.window.main_stack.set_visible_child_name("empty")

    def on_clear_filters_clicked(self, _button=None):
        """Reset every active filter so the full list is visible again."""
        self.window.search_text = ""
        if hasattr(self.window, "search_entry"):
            self.window.search_entry.set_text("")
        self.window.marked_only = False
        self.window.duplicates_only = False
        if hasattr(self.window, "marked_only_toggle"):
            self.window.marked_only_toggle.set_active(False)
        if hasattr(self.window, "duplicates_only_toggle"):
            self.window.duplicates_only_toggle.set_active(False)
        if hasattr(self.window, "updates_only_toggle"):
            self.window.updates_only_toggle.set_active(False)
        self.window.set_scope("all")
        self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
        self.update_empty_state()

