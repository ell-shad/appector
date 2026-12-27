"""Static window chrome (A-01 composition-root pass).

The window's builder region — the CSS provider, the ``win`` action group
and its accelerators, the sidebar, and the context-menu popovers — is
pure construction plus signal wiring. It lives here so ``window.py``
keeps only the composition root: instantiate the controllers, then ask
this one to build the chrome.

Behaviour is unchanged, and every widget is still stored on the window
(``self.window.<attr>``) because the rest of the UI reaches them there.
The menu *model* and its state stay in ``ContextMenuController`` and the
column builders in ``ColumnsController``; this controller owns only the
static construction.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gdk, Gio, Gtk

from ..a11y import _set_accessible_label
from ..shortcuts import SHORTCUT_ACCELERATORS, _SCOPE_ACTIONS


class ChromeController:
    """Builds the static chrome; every widget lands on the window."""

    def __init__(self, window):
        self.window = window

    def setup_css(self):
        css = """
        .sidebar-group-label {
            font-size: 0.75em;
            font-weight: bold;
            text-transform: uppercase;
            opacity: 0.6;
            margin-bottom: 4px;
            margin-top: 8px;
        }
        .manager-badge {
            font-size: 0.85em;
            font-weight: bold;
            border-radius: 6px;
            padding: 2px 8px;
        }
        /* Subtle tinted backgrounds that work in both light and dark themes */
        .manager-apt { background-color: rgba(224, 27, 36, 0.15); }
        .manager-snap { background-color: rgba(255, 120, 0, 0.15); }
        .manager-flatpak { background-color: rgba(28, 113, 216, 0.15); }
        .manager-appimage { background-color: rgba(38, 162, 105, 0.15); }
        .manager-manual { background-color: rgba(145, 65, 172, 0.15); }
        .manager-leftover { background-color: rgba(119, 118, 123, 0.15); }
        .app-grid-card {
            border-radius: 12px;
            padding: 2px;
        }
        .app-grid-card:hover {
            background-color: alpha(currentColor, 0.04);
        }
        /* Labels flagging a failed check (storage health, update and
           maintenance errors). GTK4's built-in Adwaita defines no
           .error rule, so without this the class is a silent no-op
           and failures render as ordinary white text. */
        .error {
            color: #e01b24;
        }
        """
        provider = Gtk.CssProvider()
        try:
            provider.load_from_string(css)
        except AttributeError:
            provider.load_from_data(css.encode(), len(css.encode()))

        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )


    def setup_actions(self):
        # Remove previous win group if this method is re-run during development
        try:
            self.window.insert_action_group("win", None)
        except Exception:
            pass

        self.window.action_group = Gio.SimpleActionGroup.new()

        # ------------------------------------------------------------
        # Context menu / selection actions
        # ------------------------------------------------------------
        def add_context_action(action_name, method_name, enabled=False):
            action = Gio.SimpleAction.new(action_name, None)
            callback = getattr(self.window, method_name, None)

            if callback:
                action.connect("activate", callback)
            else:
                action.connect(
                    "activate",
                    lambda a, p, n=method_name: self.window.show_message(
                        "Not available",
                        f"{n} is not implemented yet.",
                        Gtk.MessageType.WARNING,
                    ),
                )

            action.set_enabled(enabled)
            self.window.action_group.add_action(action)
            # Actions are looked up on the window (win.*), so they are
            # stored there too — not on this controller.
            setattr(self.window, f"action_{action_name.replace('-', '_')}", action)

        add_context_action("details", "on_action_details", False)
        add_context_action("view-changelog", "on_action_view_changelog", False)
        add_context_action("mark-selected", "on_action_mark_selected", False)
        add_context_action("unmark-selected", "on_action_unmark_selected", False)
        add_context_action("remove-marked", "on_action_remove_marked", False)
        add_context_action("mark-all-visible", "on_action_mark_all_visible", True)
        add_context_action("unmark-all-visible", "on_action_unmark_all_visible", True)
        add_context_action("clear-all-marks", "on_action_clear_all_marks", False)

        # ------------------------------------------------------------
        # Header / main-menu actions
        # ------------------------------------------------------------
        def add_window_action(action_name, method_name):
            action = Gio.SimpleAction.new(action_name, None)
            callback = getattr(self.window, method_name, None)

            if callback:
                # Most window actions accept no arguments.
                action.connect("activate", lambda a, p, cb=callback: cb())
            else:
                action.connect(
                    "activate",
                    lambda a, p, n=method_name: self.window.show_message(
                        "Not available",
                        f"{n} is not implemented yet.",
                        Gtk.MessageType.WARNING,
                    ),
                )

            action.set_enabled(True)
            self.window.action_group.add_action(action)
            setattr(self.window, f"action_{action_name.replace('-', '_')}", action)

        add_window_action("install", "on_install_clicked")

        add_window_action("cleanup-residuals", "on_cleanup_residuals_clicked")
        add_window_action("clean-package-cache", "on_package_cleanup_clicked")
        add_window_action("clean-app-leftovers", "on_app_leftovers_clicked")
        add_window_action("check-updates", "on_check_updates_clicked")
        add_window_action("check-appector-updates", "on_check_appector_updates")
        add_window_action("export-app-list", "on_export_app_list_clicked")
        add_window_action("export-app-list-json", "on_export_app_list_json_clicked")
        add_window_action("create-backup", "on_create_backup_clicked")
        add_window_action("restore-backup", "on_restore_backup_clicked")

        add_window_action("show-log", "on_show_log_clicked")
        add_window_action("refresh", "on_reload_clicked")
        add_window_action("refresh-apt-lists", "on_refresh_package_sources")
        add_window_action("enable-apt-repo", "on_enable_apt_repo_clicked")
        add_window_action("storage-health", "on_storage_health_clicked")

        add_window_action("mark-all", "mark_all_visible")
        add_window_action("clear-marks", "clear_all_marks")

        add_window_action("toggle-search", "_focus_search")
        add_window_action("shortcuts", "show_shortcuts_window")
        add_window_action("about", "show_about_dialog")
        add_window_action("settings", "open_settings")

        # Scope shortcuts need a distinct action per scope, because an
        # accelerator is bound to an action rather than to a parameter.
        for scope, (action_name, _accel) in _SCOPE_ACTIONS.items():
            action = Gio.SimpleAction.new(action_name, None)
            action.connect(
                "activate",
                lambda _a, _p, selected=scope: self.window.set_scope(selected),
            )
            action.set_enabled(True)
            self.window.action_group.add_action(action)
            setattr(self.window, f"action_{action_name.replace('-', '_')}", action)

        # ------------------------------------------------------------
        # Insert action group
        # ------------------------------------------------------------
        self.window.insert_action_group("win", self.window.action_group)

        # ------------------------------------------------------------
        # Keyboard shortcuts
        # ------------------------------------------------------------
        app = self.window.get_application()

        if app:
            try:
                for action_name, accelerators in SHORTCUT_ACCELERATORS:
                    app.set_accels_for_action(action_name, accelerators)
                for _scope, (action_name, accelerator) in _SCOPE_ACTIONS.items():
                    # The action lives in the "win" group, but accelerators
                    # are registered against the fully qualified name.
                    app.set_accels_for_action(f"win.{action_name}", [accelerator])
            except Exception:
                pass


    def setup_context_menu(self):
        empty_model = Gio.Menu()

        self.window.context_popover = Gtk.PopoverMenu.new_from_model(empty_model)
        self.window.context_popover.set_parent(self.window.column_view)
        self.window.context_popover.set_autohide(True)

        # G-09: the grid view gets its own popover, anchored to itself —
        # a popover is bound to one parent widget, so sharing one would
        # make the menu open in the wrong view.
        self.window.grid_context_popover = Gtk.PopoverMenu.new_from_model(empty_model)
        self.window.grid_context_popover.set_parent(self.window.grid_view)
        self.window.grid_context_popover.set_autohide(True)

        for popover in (self.window.context_popover, self.window.grid_context_popover):
            try:
                popover.set_has_arrow(True)
            except AttributeError:
                pass

        for view in (self.window.column_view, self.window.grid_view):
            right_click = Gtk.GestureClick.new()
            right_click.set_button(3)
            right_click.connect("released", self.window.on_right_click_released, view)
            view.add_controller(right_click)


    def build_sidebar(self):
        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar_box.set_size_request(248, -1)

        # Scrolled window for top groups
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content_box.set_margin_top(12)
        content_box.set_margin_bottom(12)
        content_box.set_margin_start(12)
        content_box.set_margin_end(12)

        # 1. Search
        self.window.search_entry = Gtk.SearchEntry()
        self.window.search_entry.set_hexpand(True)
        self.window.search_entry.set_placeholder_text("Search apps")
        _set_accessible_label(self.window.search_entry, "Search installed apps")
        self.window.search_entry.connect("search-changed", self.window.filtering.on_search_changed)
        content_box.append(self.window.search_entry)

        # 2. FILTER
        filter_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        filter_label = Gtk.Label(label="FILTER")
        filter_label.add_css_class("sidebar-group-label")
        filter_label.set_xalign(0.0)
        filter_box.append(filter_label)

        self.window.marked_only_toggle = Gtk.ToggleButton(label="Marked only")
        self.window.marked_only_toggle.set_tooltip_text(
            "Show only apps marked for removal"
        )
        self.window.marked_only_toggle.connect("toggled", self.window.filtering.on_marked_only_toggled)
        filter_box.append(self.window.marked_only_toggle)

        self.window.duplicates_only_toggle = Gtk.ToggleButton(label="Duplicates only")
        self.window.duplicates_only_toggle.set_tooltip_text(
            "Show only apps installed more than once"
        )
        self.window.duplicates_only_toggle.connect("toggled", self.window.filtering.on_duplicates_only_toggled)
        filter_box.append(self.window.duplicates_only_toggle)

        # Phase 2 (R2 step 5): "Has updates" narrows the list to what the
        # last update check flagged. It is insensitive until a check has
        # produced update ids, so an empty selection can never be a
        # confusing dead end on first run.
        self.window.updates_only_toggle = Gtk.ToggleButton(label="Has updates")
        self.window.updates_only_toggle.set_tooltip_text(
            "Show only apps whose last update check found an update"
        )
        self.window.updates_only_toggle.set_sensitive(False)
        self.window.updates_only_toggle.connect(
            "toggled", self.window.filtering.on_updates_only_toggled
        )
        filter_box.append(self.window.updates_only_toggle)

        # One scope selector replaces the previous pair of independent
        # "Show system items" / "System items only" toggles, which could be
        # active at the same time and produced a confusing empty list.
        scope_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scope_label = Gtk.Label(label="SCOPE")
        scope_label.add_css_class("sidebar-group-label")
        scope_label.set_xalign(0.0)

        self.window.scope_buttons = {}
        scope_group = None
        for scope in ("all", "apps", "system"):
            button = Gtk.ToggleButton(label=scope.capitalize())
            button.set_hexpand(True)
            button.connect("toggled", self.window.scope_filter.on_scope_toggled, scope)
            if scope_group is None:
                scope_group = button
            else:
                button.set_group(scope_group)
            self.window.scope_buttons[scope] = button

        self.window.scope_buttons["all"].set_active(True)
        self.window.scope_buttons["all"].set_tooltip_text(
            "Show installed applications and system items"
        )
        self.window.scope_buttons["apps"].set_tooltip_text(
            "Show applications only; hide runtimes, components, and "
            "residual configurations"
        )
        self.window.scope_buttons["system"].set_tooltip_text(
            "Show system items only: runtimes, components, and residual "
            "configurations"
        )

        scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        scope_row.set_homogeneous(True)
        for scope in ("all", "apps", "system"):
            scope_row.append(self.window.scope_buttons[scope])
        scope_row.add_css_class("linked")

        # U9: per-manager filter chips; counts refresh with every scan.
        manager_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        manager_label = Gtk.Label(label="PACKAGE SOURCE")
        manager_label.add_css_class("sidebar-group-label")
        manager_label.set_xalign(0.0)
        manager_box.append(manager_label)

        self.window.manager_filter_buttons = {}
        self.window.active_manager_filters = set()
        for manager in ("APT", "Snap", "Flatpak", "AppImage", "Manual", "Leftover"):
            chip = Gtk.ToggleButton(label=f"{manager} (0)")
            chip.set_tooltip_text(f"Show only {manager} items")
            chip.connect("toggled", self.window.filtering.on_manager_filter_toggled, manager)
            self.window.manager_filter_buttons[manager] = chip
            manager_box.append(chip)

        content_box.append(filter_box)
        content_box.append(manager_box)
        scope_holder.append(scope_label)
        scope_holder.append(scope_row)
        content_box.append(scope_holder)

        # 4. SELECTION
        selection_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        selection_label = Gtk.Label(label="SELECTION")
        selection_label.add_css_class("sidebar-group-label")
        selection_label.set_xalign(0.0)
        selection_box.append(selection_label)

        selection_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        selection_btns.set_homogeneous(True)

        self.window.mark_all_button = Gtk.Button(
            label="Mark all",
            icon_name="list-add-symbolic",
        )
        self.window.mark_all_button.set_action_name("win.mark-all")
        self.window.mark_all_button.set_tooltip_text(
            "Mark every currently visible app that is allowed to be removed"
        )
        selection_btns.append(self.window.mark_all_button)

        self.window.clear_all_marks_button = Gtk.Button(
            label="Clear",
            icon_name="edit-clear-all-symbolic",
        )
        self.window.clear_all_marks_button.set_action_name("win.clear-marks")
        self.window.clear_all_marks_button.set_tooltip_text("Remove every mark")
        selection_btns.append(self.window.clear_all_marks_button)

        selection_box.append(selection_btns)
        content_box.append(selection_box)

        scrolled.set_child(content_box)
        sidebar_box.append(scrolled)

        revealer = Gtk.Revealer()
        revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_RIGHT)
        revealer.set_reveal_child(True)
        revealer.set_child(sidebar_box)

        return revealer
