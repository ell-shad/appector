"""Selection bookkeeping + UI (A-01 extraction).

The window used to spread this over three methods: the
selection-changed handler that coalesces updates through an idle
callback, the count / label / button / revealer refresh, and the
selected-items reader. It lives here now (R2 of the Phase 5 plan)
and reaches the window only through ``self.window`` for the state it
reads and the widgets it drives; ``window.get_selected_items`` stays
as the pinned entry point for tests and the context-menu actions.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import GLib

from ..sensitivity import sensitivity_state


class SelectionController:
    """Owns which items are selected and how the UI reflects it."""

    def __init__(self, window):
        self.window = window


    def on_selection_changed(self, *args):
        if self.window._selection_ui_pending:
            return

        self.window._selection_ui_pending = True
        GLib.idle_add(self.update_selection_ui)

    def update_selection_ui(self):
        selected_items = self.get_selected_items()

        self.window.selected_count = len(selected_items)

        self.window.selected_marked_count = sum(
            1
            for item in selected_items
            if getattr(item, "marked", False)
        )

        self.window.selection_label.set_label(f"{self.window.selected_count} selected")

        state = sensitivity_state(
            selected_count=self.window.selected_count,
            selected_marked_count=self.window.selected_marked_count,
        )

        self.window.mark_button.set_sensitive(state.mark)

        self.window.unmark_button.set_visible(state.unmark_visible)
        self.window.unmark_button.set_sensitive(state.unmark)

        self.window.action_revealer.set_reveal_child(state.action_bar)

        self.window.update_context_menu_state()

        self.window._selection_ui_pending = False

        return False

    def get_selected_items(self):
        items = []

        try:
            n = self.window.selection.get_n_items()
        except Exception:
            try:
                n = self.window.sort_model.get_n_items()
            except Exception:
                n = 0

        for position in range(n):
            try:
                if self.window.selection.is_selected(position):
                    item = self.window.selection.get_item(position)
                    if item:
                        items.append(item)
            except Exception:
                continue

        return items

