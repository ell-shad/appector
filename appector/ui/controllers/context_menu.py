"""Context-menu builders (A-01 extraction).

Owns the right-click hit-testing and the context-action handlers the
window kept in its "Context menu" region. The window keeps the five
externally wired names (four string-resolved ``add_context_action``
handlers and the right-click gesture connect) as one-line delegates;
the selection entry point ``get_selected_items`` stays on the window
and is reached through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, Gio, Gtk

from ... import changelog
from ..changelog_dialog import show_changelog
from ..details_window import DetailsWindow


class ContextMenuController:
    """Hit-tests right-clicks and runs the context actions."""

    def __init__(self, window):
        self.window = window

    def get_row_item_at_y(self, y):
        try:
            row = self.window.column_view.get_row_at_y(int(y))
        except AttributeError:
            return None, None
        except Exception:
            return None, None

        if not row:
            return None, None

        try:
            item = row.get_item()
        except Exception:
            item = None

        try:
            position = row.get_position()
        except Exception:
            position = None

        return item, position

    def get_position_of_item(self, item):
        try:
            n = self.window.sort_model.get_n_items()
        except Exception:
            return None

        for position in range(n):
            try:
                if self.window.sort_model.get_item(position) is item:
                    return position
            except Exception:
                continue

        return None

    def _grid_item_at(self, x, y):
        """Item under the pointer in the grid view (G-09).

        ``Gtk.GridView`` has no ``get_row_at_y``; the picked child chain
        leads to the card, which remembers its item at bind time.
        """
        try:
            flags = getattr(Gtk, "PickFlags", None)
            pick_flags = flags.DEFAULT if flags is not None else 0
            child = self.window.grid_view.pick(x, y, pick_flags)
        except Exception:
            return None

        while child is not None:
            item = getattr(child, "_app_item", None)
            if item is not None:
                return item
            try:
                child = child.get_parent()
            except Exception:
                break
        return None

    def on_right_click_released(self, gesture, n_press, x, y, view=None):
        view = view if view is not None else self.window.column_view

        if view is self.window.grid_view:
            item = self._grid_item_at(x, y)
            position = (
                self.get_position_of_item(item) if item is not None else None
            )
        else:
            item, position = self.get_row_item_at_y(y)

        if item is not None:
            self.window.context_item = item

            if position is None:
                position = self.get_position_of_item(item)

            if position is not None:
                try:
                    if not self.window.selection.is_selected(position):
                        self.window.selection.select_item(position, True)
                except Exception:
                    pass
        else:
            selected_items = self.window.get_selected_items()

            if len(selected_items) == 1:
                self.window.context_item = selected_items[0]
            else:
                self.window.context_item = None

        self.window.selection_ui.update_selection_ui()
        self.window.update_context_menu_state()

        menu_model = self.window.build_context_menu_model()

        if menu_model.get_n_items() == 0:
            return

        popover = (
            self.window.grid_context_popover
            if view is self.window.grid_view
            else self.window.context_popover
        )
        popover.set_menu_model(menu_model)

        try:
            rect = Gdk.Rectangle()
            rect.x = int(x)
            rect.y = int(y)
            rect.width = 1
            rect.height = 1

            popover.set_pointing_to(rect)
        except Exception:
            pass

        popover.popup()

        try:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        except Exception:
            pass

    def on_action_details(self, action, param):
        item = self.window.context_item

        if not item:
            selected_items = self.window.get_selected_items()

            if len(selected_items) == 1:
                item = selected_items[0]

        if item:
            details_window = DetailsWindow(self.window, item)
            details_window.present(self.window)

    def on_action_mark_selected(self, action, param):
        items = self.window.get_selected_items()

        if not items and self.window.context_item:
            items = [self.window.context_item]

        self.window.marks.mark_items(items)

    def on_action_unmark_selected(self, action, param):
        items = self.window.get_selected_items()

        if not items and self.window.context_item:
            items = [self.window.context_item]

        self.window.marks.unmark_items(items)

    def on_action_remove_marked(self, action, param):
        self.window.on_remove_marked_clicked()

    def _changelog_item(self):
        """The item "View Changelog" would open the pane for, or None.

        One item only — a pane is per update — and only when its flag
        is up and its manager has a changelog to show (N-12).
        """
        item = self.window.context_item

        if not item:
            selected_items = self.window.get_selected_items()

            if len(selected_items) == 1:
                item = selected_items[0]

        if not item or not getattr(item, "has_update", False):
            return None
        if not changelog.supports(getattr(item, "manager", "")):
            return None
        return item

    def on_action_view_changelog(self, action, param):
        item = self._changelog_item()
        if not item:
            return
        show_changelog(
            self.window,
            getattr(item, "manager", ""),
            getattr(item, "package_id", ""),
            getattr(item, "installation", ""),
            getattr(item, "source", ""),
        )

    def build_context_menu_model(self):
        model = Gio.Menu()

        details_enabled = bool(self.window.context_item) or self.window.selected_count == 1
        mark_enabled = self.window.selected_count > 0 or bool(self.window.context_item)

        context_item_marked = False

        if self.window.context_item:
            context_item_marked = bool(getattr(self.window.context_item, "marked", False))

        unmark_enabled = self.window.selected_marked_count > 0 or context_item_marked

        remove_marked_enabled = self.window.removable_marked_count > 0

        if details_enabled:
            model.append("Details", "win.details")

        if self._changelog_item() is not None:
            model.append("View Changelog", "win.view-changelog")

        if mark_enabled:
            model.append("Mark for Removal", "win.mark-selected")

        if unmark_enabled:
            model.append("Unmark", "win.unmark-selected")

        if remove_marked_enabled:
            model.append("Remove Marked…", "win.remove-marked")

        return model

    def update_context_menu_state(self):
        if not hasattr(self.window, "action_details"):
            return

        details_enabled = bool(self.window.context_item) or self.window.selected_count == 1
        mark_enabled = self.window.selected_count > 0 or bool(self.window.context_item)

        context_item_marked = False

        if self.window.context_item:
            context_item_marked = bool(getattr(self.window.context_item, "marked", False))

        unmark_enabled = self.window.selected_marked_count > 0 or context_item_marked

        remove_marked_enabled = (
            self.window.removable_marked_count > 0 and not self.window.coordinator.busy
        )

        self.window.action_details.set_enabled(details_enabled)
        changelog_enabled = self._changelog_item() is not None
        self.window.action_view_changelog.set_enabled(changelog_enabled)
        self.window.action_mark_selected.set_enabled(mark_enabled)
        self.window.action_unmark_selected.set_enabled(unmark_enabled)
        # CONCUR-1: the gate has the final word on the destructive action,
        # whatever the counts say (this runs from both update handlers).
        self.window.action_remove_marked.set_enabled(remove_marked_enabled)
