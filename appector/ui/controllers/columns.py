"""Column-view builders (A-01 extraction).

Owns the four regions the window kept around its ``Gtk.ColumnView``:
the generic column helpers, the checkbox (marks) column, the icon +
name column and the row activator that opens the details window. The
window keeps the externally connected / controller-called names
(``on_activate``, ``on_check_toggled``, ``_apply_mark_state``) as
one-line delegates and reaches the controller only through
``self.window``.
"""

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Gtk, GdkPixbuf, Pango

from ...actions import app_key
from ...app_item import AppItem
from ... import changelog
from ...models import compare_debian_versions
from ...policy import is_blocked
from ..a11y import _set_accessible_label
from ..changelog_dialog import show_changelog
from ..details_window import DetailsWindow
from ..icons import IconPixbufCache

# Narrowest a resizable column may get. GTK 4 lets a divider drag set the
# column's fixed width to 0, which hides the column and its title.
MIN_COLUMN_WIDTH = 48

# Columns the view cannot do without: "marked" is the selection itself
# and "name" is the row's identity. Hiding either produces a table no
# one can read, so the chooser never offers them, the toggle never
# reaches them and a saved layout from an older build is corrected
# instead of honoured (ui_state restores them visible).
STRUCTURAL_COLUMNS = frozenset({"marked", "name"})


def compare_version_items(first, second, _user_data=None):
    """Sort two app rows by their package versions."""
    return compare_debian_versions(
        getattr(first, "version", ""),
        getattr(second, "version", ""),
    )


class ColumnsController:
    """Builds and binds the list's columns."""

    def __init__(self, window):
        self.window = window
        self._chooser_box = None

    # ------------------------------------------------------------
    # Columns chooser (§14 N-1): which columns are visible
    # ------------------------------------------------------------

    def build_column_chooser(self):
        """The popover shell for the header's Columns button.

        The header is built before the columns exist, so this only
        makes the container; ``populate_chooser`` fills it once the
        saved layout has been restored.
        """
        popover = Gtk.Popover()

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        heading = Gtk.Label(label="Columns")
        heading.add_css_class("heading")
        heading.set_xalign(0.0)
        box.append(heading)

        self._chooser_box = box
        popover.set_child(box)
        return popover

    def populate_chooser(self):
        """One check button per *hideable* column, starting from its state.

        Structural columns (marked, name) are skipped: offering a
        toggle that must never take effect is a lie to the user.
        """
        if self._chooser_box is None or getattr(
            self, "_chooser_populated", False
        ):
            return
        self._chooser_populated = True

        for key, column in self.window.column_widgets.items():
            if key in STRUCTURAL_COLUMNS:
                continue
            title = column.get_title() or key
            check = Gtk.CheckButton(label=title)
            check.set_active(bool(column.get_visible()))
            check.connect("toggled", self._on_column_toggled, key, column)
            self._chooser_box.append(check)

    def _on_column_toggled(self, check, key, column):
        """Apply a chooser toggle.

        The immediate save follows the view-mode precedent: the choice
        is on disk before the popover closes, so a crash cannot lose it.
        The table can never end up empty — the structural columns
        (marked, name) are always visible and are not offered here —
        so there is no last-column refusal left to make.
        """
        column.set_visible(bool(check.get_active()))
        self.sync_last_column_expand()
        self.window.save_ui_state()

    def create_column(
        self,
        title: str,
        prop: str,
        expand: bool = False,
    ):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_setup_cell)
        factory.connect("bind", self.on_bind_cell, prop)

        column = Gtk.ColumnViewColumn.new(title, factory)

        if prop == "version":
            sorter = Gtk.CustomSorter.new(compare_version_items)
        else:
            expression = Gtk.PropertyExpression.new(AppItem, None, prop)
            sorter = Gtk.StringSorter.new(expression)

        column.set_sorter(sorter)
        column.set_resizable(True)
        column.set_expand(expand)

        # GTK 4 has no minimum-width property, and a divider drag writes
        # fixed-width directly. Clamp that write instead.
        column.connect(
            "notify::fixed-width", self._keep_column_above_minimum
        )

        # No fixed width: GTK 4 has no API for an initial width other than
        # fixing it, and a fixed width overrides the width the content
        # asks for. The columns size to their content and the header drag
        # sets a width from then on.
        return column

    def _keep_column_above_minimum(self, column, _pspec):
        """Stop a divider drag from squeezing a column to nothing."""
        width = column.get_fixed_width()

        if 0 <= width < MIN_COLUMN_WIDTH:
            column.set_fixed_width(MIN_COLUMN_WIDTH)

    def create_updates_column(self):
        """The "Updates" column: the flag, and its changelog door (N-12).

        The row's ``has_update`` property drives the text; the cell
        follows the GObject property so a background check updates the
        column in place without a rebuild. With an update whose manager
        has a changelog the flag itself becomes the button that opens
        the pane — the roadmap's "behind the Update available flag".
        """
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_setup_updates_cell)
        factory.connect("bind", self.on_bind_updates_cell)
        factory.connect("unbind", self.on_unbind_updates_cell)

        column = Gtk.ColumnViewColumn.new("Updates", factory)
        sorter = Gtk.CustomSorter.new(
            lambda a, b, _ud=None: (bool(b.has_update) - bool(a.has_update))
        )
        column.set_sorter(sorter)
        column.set_resizable(True)
        column.set_expand(False)
        column.connect(
            "notify::fixed-width", self._keep_column_above_minimum
        )
        return column

    def on_setup_updates_cell(self, factory, list_item):
        # Three states, one slot: the clickable flag (an update with a
        # changelog), the plain flag (an update without one — Snap) and
        # the dash (no update). Only one is visible at a time.
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

        flag_button = Gtk.Button(label="Update available")
        flag_button.add_css_class("flat")
        flag_button.add_css_class("success")
        flag_button.set_tooltip_text(
            "Read what this update changes before installing it"
        )
        flag_button.connect(
            "clicked", self._on_updates_flag_clicked, list_item
        )

        flag_label = Gtk.Label(label="Update available")
        flag_label.add_css_class("success")

        dash = Gtk.Label(label="—")

        for widget in (flag_button, flag_label, dash):
            widget.set_visible(False)
            # One size for the whole cell: the flag's caption text and
            # the button that replaces it must not shift the column.
            widget.add_css_class("caption")
            box.append(widget)

        list_item.set_child(box)
        list_item._updates_box = box
        list_item._updates_button = flag_button
        list_item._updates_flag = flag_label
        list_item._updates_dash = dash

    def _on_updates_flag_clicked(self, button, list_item):
        item = getattr(list_item, "_updates_item", None)
        if item is None:
            return
        show_changelog(
            button,
            getattr(item, "manager", ""),
            getattr(item, "package_id", ""),
            getattr(item, "installation", ""),
            getattr(item, "source", ""),
        )

    def on_bind_updates_cell(self, factory, list_item):
        item = list_item.get_item()
        box = getattr(list_item, "_updates_box", None)
        if item is None or box is None:
            return
        list_item._updates_item = item

        flag_button = list_item._updates_button
        flag_label = list_item._updates_flag
        dash = list_item._updates_dash

        def sync(*_args):
            has = bool(getattr(item, "has_update", False))
            # The flag becomes a button only when there is a changelog
            # behind it; an update with nothing to read keeps the
            # plain label it always was.
            clickable = has and changelog.supports(item.manager)
            flag_button.set_visible(clickable)
            flag_label.set_visible(has and not clickable)
            dash.set_visible(not has)

        # Follow the GObject property so a background check updates the
        # cell in place without rebinding the row. The detail must be the
        # canonical dash form: notify::has_update matches nothing.
        watch = getattr(box, "_updates_watch", None)
        if watch is not None:
            watched, handler = watch
            try:
                watched.disconnect(handler)
            except (TypeError, RuntimeError):
                pass
        handler = item.connect("notify::has-update", sync)
        box._updates_watch = (item, handler)
        sync()

    def on_unbind_updates_cell(self, factory, list_item):
        box = getattr(list_item, "_updates_box", None)
        if box is None:
            return
        if hasattr(list_item, "_updates_item"):
            list_item._updates_item = None
        watch = getattr(box, "_updates_watch", None)
        if watch is None:
            return
        watched, handler = watch
        box._updates_watch = None
        try:
            watched.disconnect(handler)
        except (TypeError, RuntimeError):
            pass

    def sync_last_column_expand(self):
        """Give the spare width to the last visible column.

        Without an expanding column the table stops at its content width
        and an empty strip of window is left after the last column. Only
        the last visible column expands; the others keep the width the
        user drags, so only the table's right edge fills the window.
        """
        columns = list(getattr(self.window, "column_widgets", {}).values())
        visible = [column for column in columns if column.get_visible()]
        last = visible[-1] if visible else None

        for column in columns:
            expand = column is last
            if column.get_expand() != expand:
                column.set_expand(expand)

    def create_manager_column(self):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_setup_manager_cell)
        factory.connect("bind", self.on_bind_manager_cell)

        column = Gtk.ColumnViewColumn.new("Type", factory)
        expression = Gtk.PropertyExpression.new(AppItem, None, "manager")
        sorter = Gtk.StringSorter.new(expression)

        column.set_sorter(sorter)
        column.set_resizable(True)
        column.set_expand(False)
        column.connect(
            "notify::fixed-width", self._keep_column_above_minimum
        )

        return column

    def on_setup_manager_cell(self, factory, list_item):
        label = Gtk.Label()
        label.set_xalign(0.5)
        label.set_halign(Gtk.Align.CENTER)
        label.set_valign(Gtk.Align.CENTER)
        label.set_margin_top(2)
        label.set_margin_bottom(2)
        label.set_margin_start(6)
        label.set_margin_end(6)
        label.add_css_class("manager-badge")
        list_item.set_child(label)

    def on_bind_manager_cell(self, factory, list_item):
        item = list_item.get_item()
        label = list_item.get_child()
        if item is None or label is None:
            return

        manager = getattr(item, "manager", "")
        label.set_label(manager)

        # Reset classes
        for cls in [
            "manager-apt",
            "manager-snap",
            "manager-flatpak",
            "manager-appimage",
            "manager-manual",
            "manager-leftover",
        ]:
            label.remove_css_class(cls)

        # Apply specific tint
        if manager == "APT":
            label.add_css_class("manager-apt")
        elif manager == "Snap":
            label.add_css_class("manager-snap")
        elif manager == "Flatpak":
            label.add_css_class("manager-flatpak")
        elif manager == "AppImage":
            label.add_css_class("manager-appimage")
        elif manager == "Manual":
            label.add_css_class("manager-manual")
        elif manager == "Leftover":
            label.add_css_class("manager-leftover")
    def on_setup_cell(self, factory, list_item):
        label = Gtk.Label()
        label.set_xalign(0.0)
        label.set_halign(Gtk.Align.START)
        label.set_ellipsize(Pango.EllipsizeMode.END)

        list_item.set_child(label)

    def on_bind_cell(self, factory, list_item, prop):
        item = list_item.get_item()
        label = list_item.get_child()
        if item is None or label is None:
            return

        value = getattr(item, prop, "")

        if prop == "installed_at":
            if not value:
                value = "—"
                label.add_css_class("dim-label")
            else:
                label.remove_css_class("dim-label")
        elif prop == "version" and not value:
            value = "-"
        elif prop == "marked_label" and not value:
            value = ""

        label.set_label(str(value))

        # Add tooltips for truncated cells
        if prop in ("source", "version"):
            label.set_tooltip_text(str(value) if value and value != "-" and value != "—" else "")

    # ------------------------------------------------------------
    # Checkbox column
    # ------------------------------------------------------------

    def create_check_column(self):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_setup_check_cell)
        factory.connect("bind", self.on_bind_check_cell)
        # G-06: the item→check sync must die with the recycled row, or a
        # dead check would be touched by the next mark on its old item.
        factory.connect("unbind", self.on_unbind_check_cell)

        column = Gtk.ColumnViewColumn.new("Marked", factory)

        expression = Gtk.PropertyExpression.new(AppItem, None, "marked_label")
        sorter = Gtk.StringSorter.new(expression)
        # G-06: kept so a mark change can say sorter.changed(DIFFERENT)
        # instead of resetting the view's sorter to force a re-sort.
        self.window.marked_sorter = sorter

        column.set_sorter(sorter)
        column.set_resizable(False)

        return column

    def on_setup_check_cell(self, factory, list_item):
        check = Gtk.CheckButton()

        check.set_halign(Gtk.Align.CENTER)
        check.set_valign(Gtk.Align.CENTER)
        # G-08: the check is the keyboard path for marking a row, so it
        # stays focusable (it used to be explicitly removed from the tab
        # chain).
        _set_accessible_label(check, "Mark for removal")

        list_item.set_child(check)

    def on_bind_check_cell(self, factory, list_item):
        item = list_item.get_item()
        check = list_item.get_child()

        if item is None or check is None:
            return

        old_handler_id = getattr(check, "_app_manager_handler_id", None)

        if old_handler_id is not None:
            try:
                check.handler_disconnect(old_handler_id)
            except Exception:
                pass

        # G-06: drop the sync from a previously bound item before wiring
        # this one (the factory recycles check widgets across rows).
        self._drop_marked_sync(check)

        check.set_active(bool(getattr(item, "marked", False)))
        blocked = is_blocked(item)
        check.set_sensitive(not blocked)
        check.set_tooltip_text(
            "This package is protected from removal."
            if blocked
            else f"Mark {getattr(item, 'name', 'app')} for removal"
        )

        # A mark set from the toolbar or context menu lands on the item's
        # properties; the visible check follows through notify instead of
        # the whole list being rebuilt.
        sync_id = item.connect(
            "notify::marked", self._on_item_marked_changed, check
        )
        check._marked_sync = (item, sync_id)

        handler_id = check.connect("toggled", self.on_check_toggled, item)
        check._app_manager_handler_id = handler_id

    def on_unbind_check_cell(self, factory, list_item):
        """Release the item→check sync when the row is recycled (G-06)."""
        check = list_item.get_child()
        if check is not None:
            self._drop_marked_sync(check)

    @staticmethod
    def _drop_marked_sync(check):
        sync = getattr(check, "_marked_sync", None)
        if sync is None:
            return
        item, sync_id = sync
        try:
            item.disconnect(sync_id)
        except Exception:
            pass
        check._marked_sync = None

    def _on_item_marked_changed(self, item, _pspec, check):
        try:
            check.set_active(bool(getattr(item, "marked", False)))
        except Exception:
            pass

    def on_check_toggled(self, check, item):
        key = app_key(item)
        active = check.get_active()

        # G-06: the programmatic sync above (a mark set elsewhere) lands
        # here through "toggled" — the state already matches, so there is
        # nothing to save or re-apply.
        if (
            bool(getattr(item, "marked", False)) == active
            and (key in self.window.marked_keys) == active
        ):
            return

        if active:
            self.window.marked_keys.add(key)
        else:
            self.window.marked_keys.discard(key)

        self.window.save_marked_keys()
        self._apply_mark_state()  # apply to all rows sharing the same key

    def _apply_mark_state(self, items=None):
        """Apply the mark set to the live rows (G-06: incremental).

        The rows keep their objects — no list splice, so selection,
        scroll and open details windows stay valid. The mark lands on
        the item's properties (bound cells follow through notify), the
        marked-only filter re-evaluates, and the marked sorter announces
        ``changed(DIFFERENT)`` so a view sorted by Marked re-sorts
        without the old set-sorter(None) reset.
        """
        if items is None:
            items = [
                self.window.list_store.get_item(position)
                for position in range(self.window.list_store.get_n_items())
            ]

        for item in items:
            if item is None:
                continue
            marked = app_key(item) in self.window.marked_keys
            item.marked = marked
            item.marked_label = "✓" if marked else ""

        if self.window.marked_only:
            self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

        sorter = getattr(self.window, "marked_sorter", None)
        if sorter is not None:
            try:
                sorter.changed(Gtk.SorterChange.DIFFERENT)
            except Exception:
                pass

        self.window.marks.update_marked_ui()
        self.window.selection_ui.update_selection_ui()

    # ------------------------------------------------------------
    # Icon + name column
    # ------------------------------------------------------------

    def create_name_column(self):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.on_setup_name_cell)
        factory.connect("bind", self.on_bind_name_cell)
        factory.connect("unbind", self.on_unbind_name_cell)

        column = Gtk.ColumnViewColumn.new("Name", factory)

        expression = Gtk.PropertyExpression.new(AppItem, None, "name")
        sorter = Gtk.StringSorter.new(expression)

        column.set_sorter(sorter)
        column.set_resizable(True)
        column.connect(
            "notify::fixed-width", self._keep_column_above_minimum
        )
        # Name does not expand. GTK gives all spare width to expanding
        # columns on every allocation, so a dragged width on the Name
        # column was reset at once and resizing another column only moved
        # space into or out of Name. Name sizes to its content and the
        # user's drags; only the last visible column expands.
        column.set_expand(False)

        return column

    def on_setup_name_cell(self, factory, list_item):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        image = Gtk.Image()
        image.set_pixel_size(16)

        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        name_label = Gtk.Label()
        name_label.set_xalign(0.0)
        name_label.set_halign(Gtk.Align.START)
        name_label.set_hexpand(True)
        name_label.set_ellipsize(Pango.EllipsizeMode.END)
        package_label = Gtk.Label()
        package_label.set_xalign(0.0)
        package_label.set_halign(Gtk.Align.START)
        package_label.set_hexpand(True)
        package_label.set_ellipsize(Pango.EllipsizeMode.END)
        package_label.set_selectable(True)
        package_label.add_css_class("caption")
        package_label.add_css_class("dim-label")
        labels.set_hexpand(True)

        box.append(image)
        labels.append(name_label)
        labels.append(package_label)
        box.append(labels)
        duplicate_label = Gtk.Label(label="Duplicate")
        duplicate_label.add_css_class("caption")
        duplicate_label.add_css_class("dim-label")
        box.append(duplicate_label)

        list_item.set_child(box)

    def on_bind_name_cell(self, factory, list_item):
        item = list_item.get_item()
        box = list_item.get_child()

        if item is None or box is None:
            return

        image = box.get_first_child()

        if image is None:
            return

        labels = image.get_next_sibling()

        if labels is None:
            return

        name_label = labels.get_first_child()
        package_label = name_label.get_next_sibling() if name_label else None
        if name_label is None or package_label is None:
            return

        name = getattr(item, "name", "") or "-"
        package_id = getattr(item, "package_id", "") or ""
        name_label.set_label(name)
        name_label.set_tooltip_text(name)
        package_label.set_label(package_id)
        package_label.set_tooltip_text(package_id)
        package_label.set_visible(bool(package_id))
        duplicate_label = labels.get_next_sibling()
        if duplicate_label:
            duplicate_label.set_visible(bool(getattr(item, "is_duplicate", False)))

        self.set_image_from_icon(image, getattr(item, "icon", ""))

    def on_unbind_name_cell(self, factory, list_item):
        pass  # no per-row watches to drop

    def _icon_pixbuf_cache(self):
        """Decoded file icons, kept across list rebuilds (G-06)."""
        cache = getattr(self.window, "_icon_cache", None)

        if cache is None:
            cache = IconPixbufCache(
                lambda path, size: GdkPixbuf.Pixbuf.new_from_file_at_scale(
                    path,
                    size,
                    size,
                    True,
                )
            )
            self.window._icon_cache = cache

        return cache

    def set_image_from_icon(self, image, icon, pixel_size=16):
        fallback = "application-x-executable-symbolic"

        image.set_pixel_size(pixel_size)

        if not icon:
            image.set_from_icon_name(fallback)
            return

        icon_path = Path(icon).expanduser()

        if icon.startswith("/") or icon.startswith("~"):
            pixbuf = None

            if icon_path.exists():
                pixbuf = self._icon_pixbuf_cache().get(
                    str(icon_path),
                    pixel_size,
                )

            if pixbuf is not None:
                image.set_from_pixbuf(pixbuf)
                return

            image.set_from_icon_name(fallback)
            return

        image.set_from_icon_name(icon)

    # ------------------------------------------------------------
    # Details
    # ------------------------------------------------------------

    def on_activate(self, column_view, position):
        try:
            item = self.window.selection.get_item(position)
        except Exception:
            item = None

        if item:
            details_window = DetailsWindow(self.window, item)
            details_window.present(self.window)
