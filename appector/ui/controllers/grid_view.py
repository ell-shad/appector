"""Grid card view builders (A-01 extraction).

Owns the card factories and the view-mode toggle the window kept
between the purge-backup expander and the column delegates: the grid
cards that mirror the column list in card layout. The window keeps the
toggle as a one-line delegate (the residuals signature pin names it)
and reaches the controller only through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk, Pango

from ...policy import is_blocked


class GridViewController:
    """Builds and binds the grid (card) view items."""

    def __init__(self, window):
        self.window = window

    def on_view_mode_toggled(self, button, mode):
        if not button.get_active():
            return
        self.window.view_mode = mode
        if hasattr(self.window, "view_stack"):
            self.window.view_stack.set_visible_child_name(mode)
        self.window.save_ui_state()

    def on_setup_grid_item(self, factory, list_item):
        card = Gtk.Frame()
        card.add_css_class("app-grid-card")

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
        )
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(12)
        content.set_margin_end(12)

        header = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
        )
        check = Gtk.CheckButton()
        check.set_valign(Gtk.Align.START)
        icon = Gtk.Image()
        icon.set_pixel_size(40)
        icon.set_valign(Gtk.Align.START)
        name = Gtk.Label()
        name.set_xalign(0)
        name.set_yalign(0)
        name.set_wrap(True)
        name.set_max_width_chars(28)
        name.set_hexpand(True)
        name.add_css_class("heading")
        header.append(check)
        header.append(icon)
        header.append(name)

        package_id = Gtk.Label()
        package_id.set_xalign(0)
        package_id.set_wrap(True)
        package_id.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        package_id.set_max_width_chars(40)
        package_id.set_selectable(True)
        package_id.add_css_class("caption")
        package_id.add_css_class("dim-label")
        origin = Gtk.Label()
        origin.set_xalign(0)
        origin.set_ellipsize(Pango.EllipsizeMode.END)
        origin.set_max_width_chars(40)
        origin.add_css_class("dim-label")
        extra = Gtk.Label()
        extra.set_xalign(0)
        extra.set_ellipsize(Pango.EllipsizeMode.END)
        extra.set_max_width_chars(40)
        extra.add_css_class("caption")
        extra.add_css_class("dim-label")

        content.append(header)
        content.append(package_id)
        content.append(origin)
        content.append(extra)
        card.set_child(content)
        list_item.set_child(card)

    def on_bind_grid_item(self, factory, list_item):
        item = list_item.get_item()
        card = list_item.get_child()
        if item is None or card is None:
            return

        # G-09: the card remembers its item so a right-click can pick it
        # (the grid has no get_row_at_y like the table view).
        card._app_item = item

        content = card.get_child()
        header = content.get_first_child()
        check = header.get_first_child()
        icon = check.get_next_sibling()
        name = icon.get_next_sibling()
        package_id = header.get_next_sibling()
        origin = package_id.get_next_sibling()
        extra = origin.get_next_sibling()

        handler_id = getattr(check, "_app_manager_handler_id", None)
        if handler_id is not None:
            try:
                check.handler_disconnect(handler_id)
            except (TypeError, RuntimeError):
                pass
        check.set_active(bool(item.marked))
        check.set_sensitive(not is_blocked(item))
        check.set_tooltip_text(
            "This package is protected from removal."
            if is_blocked(item)
            else f"Mark {item.name} for removal"
        )
        check._app_manager_handler_id = check.connect(
            "toggled",
            self.window.on_check_toggled,
            item,
        )

        name.set_label(item.name or item.package_id)
        name.set_tooltip_text(item.name or item.package_id)
        package_id.set_label(item.package_id)
        package_id.set_tooltip_text(item.package_id)
        origin.set_label(f"{item.manager} · {item.source}")
        origin.set_tooltip_text(f"{item.manager} · {item.source}")
        if extra is not None:
            # Phase 2 (R2 step 5): the same live badge as the column
            # view, folded into the card's "extra" line. The bits are a
            # closure so the notify::has_update watch below can recompute
            # them the moment a check changes the id set.
            def sync_extra(*_args):
                bits = []
                if getattr(item, "version", ""):
                    bits.append(str(item.version))
                if getattr(item, "is_duplicate", False):
                    bits.append("Duplicate")
                if getattr(item, "has_update", False):
                    bits.append("Update available")
                extra.set_label(" · ".join(bits))
                extra.set_visible(bool(bits))

            watch = getattr(card, "_update_watch", None)
            if watch is not None:
                watched_item, handler_id = watch
                try:
                    watched_item.disconnect(handler_id)
                except (TypeError, RuntimeError):
                    pass
                card._update_watch = None
            card._update_watch = (
                item,
                # Canonical dash form: notify::has_update matches nothing.
                item.connect("notify::has-update", sync_extra),
            )
            sync_extra()
        # G-02: the grid card asks for 40 px; the shared helper must not
        # override it back to the list-view 16 px.
        self.window.columns.set_image_from_icon(icon, item.icon, pixel_size=40)
