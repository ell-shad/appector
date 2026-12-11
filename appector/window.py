import json

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Gtk, Adw, Gio, GLib, Gdk

from .app_item import AppItem
from .ui.controllers.maintenance import MaintenanceController
from .ui.controllers.removal import RemovalController
from .ui.controllers.updates import UpdatesController
from .ui.controllers.install_files import InstallFilesController
from .ui.controllers.flatpak_install import FlatpakInstallController
from .ui.controllers.install_dialog import InstallDialogController
from .ui.controllers.filtering import FilteringController
from .ui.controllers.selection import SelectionController
from .ui.controllers.marks import MarksController
from .ui.controllers.scope import ScopeController
from .ui.controllers.dialogs import DialogsController
from .ui.controllers.scanning import ScanningController
from .ui.controllers.columns import ColumnsController
from .ui.controllers.context_menu import ContextMenuController
from .ui.controllers.grid_view import GridViewController
from .ui.controllers.flow import FlowController
from .ui.controllers.empty_state import EmptyStateController
from .ui.tasks import run_async
from .flow import FlowCoordinator
from . import __version__
from .updater import check_for_update
from ._proc import _log_action, state_dir
from .paths import write_private_json
from .ui.shortcuts import SHORTCUT_ACCELERATORS, _SCOPE_ACTIONS
from .ui.a11y import _set_accessible_label


def _app_coordinator(app):
    """The app-wide :class:`FlowCoordinator` (CONCUR-1).

    It lives on the application object so every window shares one gate —
    two flows at once is impossible even with more than one window.
    Plain ``Adw.Application`` instances (the Xvfb tests build one) get a
    coordinator attached lazily, so ownership does not depend on the
    concrete application class.
    """
    coordinator = getattr(app, "flow_coordinator", None)
    if coordinator is None:
        coordinator = FlowCoordinator()
        try:
            app.flow_coordinator = coordinator
        except (AttributeError, TypeError):
            # An application object that rejects attributes (a mock with
            # a fixed spec, say): fall back to per-window ownership; the
            # gate still holds for every flow this window starts.
            pass
    return coordinator


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(
            application=app,
            title="Appector",
            default_width=1250,
            default_height=760,
        )
        self.set_icon_name("com.appector.appector")

        self.search_text = ""
        self.marked_only = False
        self.duplicates_only = False
        self.scope = "all"
        self.show_installed_column = False
        # Scope-derived visibility flags, kept in sync by
        # `_sync_legacy_scope_flags`.
        self.show_leftovers = True
        self.show_advanced_apps = True
        self.hide_basic_apps = False
        self.current_apps = []
        # A-01 seam 11: mark persistence + marking (registered
        # before the mark load below, which goes through it).
        self.marks = MarksController(self)
        # A-01 seam 12: the scope-filter region.
        self.scope_filter = ScopeController(self)
        # A-01 seam 13: the message-dialog builders.
        self.dialogs = DialogsController(self)
        # A-01 seam 15: the scanning workflow.
        self.scanning = ScanningController(self)
        # A-01 seam 16: the column-view builders.
        self.columns = ColumnsController(self)
        # A-01 seam 17: the context menu.
        self.context_menu = ContextMenuController(self)
        # A-01 seam 18: the grid card view.
        self.grid_ui = GridViewController(self)
        # A-01 seam 20: the empty-state region.
        self.empty_state = EmptyStateController(self)
        # Staged removal marks survive restarts; keys that no longer match a
        # scanned app are pruned on the first scan.
        self.marked_keys = self.marks.load_marked_keys()
        self.context_item = None
        self.selected_count = 0
        self.selected_marked_count = 0
        self.removable_marked_count = 0
        # CONCUR-1: the one gate every operation starts through.
        self.coordinator = _app_coordinator(app)
        # A-01 seam 19: the CONCUR-1 flow helpers.
        self.flow_ui = FlowController(self)
        # The coordinator owns the operation controls: every window
        # attached to this app's gate dims them here, not per handler.
        self.coordinator.observe(self.flow_ui._on_flow_changed)
        # A-01: workflows leave window.py one controller at a time; the
        # leftover purge was the first seam (it owns its pending keys).
        self.maintenance = MaintenanceController(self)
        # A-01 seam 3: the marked-batch removal workflow.
        self.removal = RemovalController(self)
        # A-01 seam 4: the update-check / update-installation workflows.
        self.updates = UpdatesController(self)
        # A-01 seam 5: the deb/flatpakref/AppImage file-install batch.
        self.install_files = InstallFilesController(self)
        # A-01 seam 7: flatpak source install + Add-Flathub remote.
        self.flatpak_install = FlatpakInstallController(self)
        # A-01 seam 8: the install dialog's wiring + handlers.
        self.install_dialog = InstallDialogController(self)
        # A-01 seam 9: the list's filtering + sorting handlers.
        self.filtering = FilteringController(self)
        # A-01 seam 10: selection counts + UI bookkeeping.
        self.selection_ui = SelectionController(self)
        # A refresh asked for while the gate was closed runs on release.
        self._pending_reload = False
        # Scan state for the coordinator observer: the refresh button is
        # action-linked (win.refresh), so the observer must re-assert it
        # against a scan that may run ungated behind a report.
        self._scanning = False
        self._selection_ui_pending = False
        self.view_mode = self.load_ui_state().get("view_mode", "table")
        if self.view_mode not in {"table", "grid"}:
            self.view_mode = "table"

        self._setup_css()
        self._setup_actions()

        # ------------------------------------------------------------
        # Header Bar (Redesigned)
        # ------------------------------------------------------------
        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(
            title="Appector",
            subtitle="Linux app manager",
        )
        header.set_title_widget(self.window_title)

        # Left: Sidebar toggle
        self.sidebar_toggle_btn = Gtk.ToggleButton(
            icon_name="sidebar-show-symbolic",
            tooltip_text="Toggle Sidebar",
        )
        _set_accessible_label(self.sidebar_toggle_btn, "Toggle sidebar")
        self.sidebar_toggle_btn.set_active(True)
        self.sidebar_toggle_btn.connect("toggled", self.on_sidebar_toggle_btn_toggled)
        header.pack_start(self.sidebar_toggle_btn)

        # Keep display-mode controls beside navigation, separate from the main menu.
        self.table_view_button = Gtk.ToggleButton(
            icon_name="view-list-symbolic",
            tooltip_text="Table view",
        )
        self.grid_view_button = Gtk.ToggleButton(
            icon_name="view-grid-symbolic",
            tooltip_text="Grid view",
        )
        self.grid_view_button.set_group(self.table_view_button)
        _set_accessible_label(self.table_view_button, "Table view")
        _set_accessible_label(self.grid_view_button, "Grid view")
        self.table_view_button.set_active(self.view_mode == "table")
        self.grid_view_button.set_active(self.view_mode == "grid")
        self.table_view_button.connect(
            "toggled",
            self.on_view_mode_toggled,
            "table",
        )
        self.grid_view_button.connect(
            "toggled",
            self.on_view_mode_toggled,
            "grid",
        )
        view_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        view_controls.add_css_class("linked")
        view_controls.append(self.table_view_button)
        view_controls.append(self.grid_view_button)
        header.pack_start(view_controls)

        # Header count label: shows what is actually on screen, so the
        # subtitle is never stale after filtering.
        self.count_label = Gtk.Label(label="")
        self.count_label.add_css_class("dim-label")
        self.count_label.set_valign(Gtk.Align.CENTER)
        header.pack_end(self.count_label)

        self.reload_button = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text="Refresh",
        )
        _set_accessible_label(self.reload_button, "Refresh installed app list")
        self.reload_button.add_css_class("flat")
        self.reload_button.set_action_name("win.refresh")
        header.pack_end(self.reload_button)

        self.scan_spinner = Gtk.Spinner()
        self.scan_spinner.set_tooltip_text("Scanning installed apps")
        self.scan_spinner.set_visible(False)
        self.scan_spinner.set_valign(Gtk.Align.CENTER)
        _set_accessible_label(self.scan_spinner, "Scanning installed apps")
        header.pack_end(self.scan_spinner)

        # ------------------------------------------------------------
        # Primary menu
        # ------------------------------------------------------------
        primary_menu_model = Gio.Menu()

        # Install: only one entry today, so it stays directly at the top
        # level instead of creating a one-item section.
        primary_menu_model.append("Install apps…", "win.install")

        # Maintenance
        maintenance_section = Gio.Menu()
        maintenance_section.append("Cleanup & residuals…", "win.cleanup-residuals")
        primary_menu_model.append_section("Maintenance", maintenance_section)

        # Updates: both update checks belong together.
        updates_section = Gio.Menu()
        updates_section.append("Installed app updates…", "win.check-updates")
        updates_section.append("Appector updates…", "win.check-appector-updates")
        primary_menu_model.append_section("Updates", updates_section)

        # Export: CSV and JSON share a parent instead of two loose items.
        export_section = Gio.Menu()
        export_section.append("Export as CSV…", "win.export-app-list")
        export_section.append("Export as JSON…", "win.export-app-list-json")
        primary_menu_model.append_section("Export", export_section)

        view_section = Gio.Menu()
        view_section.append(
            "Show installed column",
            "win.toggle-installed-column",
        )
        primary_menu_model.append_section("View", view_section)

        # Tools / help
        tools_section = Gio.Menu()
        tools_section.append("Activity Log", "win.show-log")
        tools_section.append("Keyboard Shortcuts", "win.shortcuts")
        primary_menu_model.append_section("Tools", tools_section)

        # About last, unlabelled so it renders as a plain trailing item.
        primary_menu_model.append("About Appector", "win.about")
        primary_menu_model.append("Quit", "app.quit")

        if not hasattr(self, "primary_menu_btn"):
            self.primary_menu_btn = Gtk.MenuButton()
            self.primary_menu_btn.set_icon_name("open-menu-symbolic")
            self.primary_menu_btn.set_tooltip_text("Main Menu")
            _set_accessible_label(self.primary_menu_btn, "Main menu")
            header.pack_end(self.primary_menu_btn)

        self.primary_menu_btn.set_menu_model(primary_menu_model)

        # ------------------------------------------------------------
        # Data model & Column View (Unchanged)
        # ------------------------------------------------------------
        self.list_store = Gio.ListStore(item_type=AppItem)
        self.custom_filter = Gtk.CustomFilter.new(self.filtering.filter_func)
        self.filter_model = Gtk.FilterListModel.new(self.list_store, self.custom_filter)
        self.sort_model = Gtk.SortListModel.new(self.filter_model)
        self.selection = Gtk.MultiSelection.new(self.sort_model)
        self.selection.connect("selection-changed", self.selection_ui.on_selection_changed)

        self.column_view = Gtk.ColumnView(model=self.selection)
        self.column_view.set_show_column_separators(True)
        try:
            self.column_view.set_show_row_separators(True)
        except AttributeError:
            pass
        try:
            self.column_view.set_reorderable(False)
        except AttributeError:
            pass
        self.column_view.connect("activate", self.on_activate)
        self.column_view.connect("notify::sorter", self.filtering.on_sorter_changed)
        self.column_view.set_hexpand(True)
        self.column_view.set_vexpand(True)

        marked_column = self.columns.create_check_column()
        name_column = self.columns.create_name_column()
        source_column = self.columns.create_column("Origin", "source", expand=False, min_width=160, fixed_width=200)
        manager_column = self.columns.create_manager_column()
        version_column = self.columns.create_column("Version", "version", expand=False, min_width=120, fixed_width=160)

        self.installed_column = self.columns.create_column(
            "Installed",
            "installed_at",
            expand=False,
            min_width=110,
            fixed_width=130,
        )
        self.installed_column.set_visible(False)

        for column in [
            marked_column,
            name_column,
            source_column,
            manager_column,
            version_column,
            self.installed_column,
        ]:
            self.column_view.append_column(column)

        self.column_widgets = {
            "marked": marked_column, "name": name_column, "source": source_column,
            "manager": manager_column, "version": version_column,
            "installed": self.installed_column,
        }

        self.restore_ui_state()
        self.connect("close-request", self.on_close_request)
        # A window of the right size should open at that size, not just hint it.
        self.connect("map", self._on_map_once)

        try:
            self.column_view.sort_by_column(name_column, Gtk.SortType.ASCENDING)
        except AttributeError:
            self.sort_model.set_sorter(name_column.get_sorter())

        sorter = self.column_view.get_sorter()
        if sorter:
            self.sort_model.set_sorter(sorter)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(self.column_view)
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)
        # Kept as attributes so a rebuild can restore the scroll position.
        self.column_scrolled = scrolled

        grid_factory = Gtk.SignalListItemFactory()
        grid_factory.connect("setup", self.grid_ui.on_setup_grid_item)
        grid_factory.connect("bind", self.grid_ui.on_bind_grid_item)
        self.grid_view = Gtk.GridView.new(self.selection, grid_factory)
        self.grid_view.set_min_columns(1)
        self.grid_view.set_max_columns(6)
        self.grid_view.set_single_click_activate(False)
        self.grid_view.connect("activate", self.on_activate)
        self.grid_view.set_hexpand(True)
        self.grid_view.set_vexpand(True)

        grid_scrolled = Gtk.ScrolledWindow()
        grid_scrolled.set_policy(
            Gtk.PolicyType.AUTOMATIC,
            Gtk.PolicyType.AUTOMATIC,
        )
        grid_scrolled.set_child(self.grid_view)
        grid_scrolled.set_hexpand(True)
        grid_scrolled.set_vexpand(True)
        self.grid_scrolled = grid_scrolled

        self.view_stack = Gtk.Stack()
        self.view_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.view_stack.add_titled(scrolled, "table", "Table")
        self.view_stack.add_titled(grid_scrolled, "grid", "Grid")
        self.view_stack.set_visible_child_name(self.view_mode)

        self._setup_context_menu()

        # Contextual selection action bar
        self.action_bar = Gtk.ActionBar()
        self.selection_label = Gtk.Label(label="0 selected")
        self.selection_label.add_css_class("dim-label")
        self.selection_label.set_margin_end(12)

        self.mark_button = Gtk.Button(label="Mark")
        self.mark_button.set_tooltip_text("Mark selected apps for removal")
        self.mark_button.add_css_class("suggested-action")
        self.mark_button.add_css_class("pill")
        self.mark_button.set_sensitive(False)
        self.mark_button.connect("clicked", self.on_mark_clicked)

        self.unmark_button = Gtk.Button(label="Unmark")
        self.unmark_button.set_tooltip_text("Unmark selected apps")
        self.unmark_button.add_css_class("pill")
        self.unmark_button.set_sensitive(False)
        self.unmark_button.connect("clicked", self.on_unmark_clicked)

        self.action_bar.pack_start(self.selection_label)
        self.action_bar.pack_start(self.mark_button)
        self.action_bar.pack_start(self.unmark_button)

        self.action_revealer = Gtk.Revealer()
        self.action_revealer.set_child(self.action_bar)
        self.action_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.action_revealer.set_reveal_child(False)

        self.remove_action_bar = Gtk.ActionBar()
        self.remove_marked_summary = Gtk.Label(label="0 marked")
        self.remove_marked_summary.add_css_class("dim-label")
        self.remove_marked_button = Gtk.Button(label="Remove marked…")
        self.remove_marked_button.add_css_class("destructive-action")
        self.remove_marked_button.set_action_name("win.remove-marked")
        self.remove_action_bar.pack_start(self.remove_marked_summary)
        self.remove_action_bar.pack_end(self.remove_marked_button)

        self.remove_action_revealer = Gtk.Revealer()
        self.remove_action_revealer.set_child(self.remove_action_bar)
        self.remove_action_revealer.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_UP
        )
        self.remove_action_revealer.set_reveal_child(False)

        # Main Stack for Empty States
        self.main_stack = Gtk.Stack()
        self.main_stack.set_hexpand(True)
        self.main_stack.set_vexpand(True)

        self.empty_page = Adw.StatusPage()
        self.empty_page.set_icon_name("edit-find-symbolic")
        self.empty_page.set_title("No apps found")
        self.empty_page.set_description("Try changing your search or filters.")
        # An empty state should offer the next step, not just state the
        # problem. The button only appears when a filter is actually active.
        self.clear_filters_button = Gtk.Button(label="Clear filters")
        self.clear_filters_button.add_css_class("pill")
        self.clear_filters_button.set_visible(False)
        self.clear_filters_button.connect(
            "clicked", self.empty_state.on_clear_filters_clicked
        )
        self.empty_page.set_child(self.clear_filters_button)

        self.main_stack.add_named(self.view_stack, "list")
        self.main_stack.add_named(self.empty_page, "empty")
        self.filter_model.connect("items-changed", self.on_filter_items_changed)

        # Sidebar
        self.sidebar_revealer = self._build_sidebar()
        sidebar_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        sidebar_wrap.set_hexpand(False)
        sidebar_wrap.append(self.sidebar_revealer)
        sidebar_wrap.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))

        # Main content assembly
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main_box.set_hexpand(True)
        main_box.set_vexpand(True)
        main_box.append(self.main_stack)
        main_box.append(self.action_revealer)
        main_box.append(self.remove_action_revealer)

        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        content.set_hexpand(True)
        content.set_vexpand(True)
        content.append(sidebar_wrap)
        content.append(main_box)

        # F6/U8: "1,204 apps" is not an error, but a silently short count
        # is. The banner names the sources that failed or are missing, and
        # offers the per-source detail.
        self.scan_banner = Adw.Banner()
        self.scan_banner.set_button_label("Details")
        self.scan_banner.connect(
            "button-clicked", self.scanning.on_scan_banner_details
        )

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(header)
        outer.append(self.scan_banner)
        outer.append(content)
        outer.set_hexpand(True)
        outer.set_vexpand(True)

        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(outer)
        self.set_content(self.toast_overlay)
        self.install_dialog._add_file_drop_target(self, self.install_dialog.on_main_files_dropped)

        # Initial scan (single call; a duplicate call previously spawned two
        # concurrent scan threads and toggled button sensitivity twice).
        # Apply the coordinator-owned sensitivity first, so a window
        # created while another flow runs starts with dark controls.
        self.flow_ui._on_flow_changed()
        self.scanning.on_reload_clicked(self.reload_button)

    def _ui_state_path(self):
        return self._state_dir() / "ui.json"

    def load_ui_state(self):
        try:
            path = self._ui_state_path()
            data = json.loads(path.read_text(encoding="utf-8"))

            if isinstance(data, dict):
                return data
        except Exception:
            pass

        return {}

    def save_ui_state(self):
        try:
            state = self.load_ui_state()

            if hasattr(self, "column_widgets"):
                widths = {}

                for title, column in self.column_widgets.items():
                    try:
                        width = column.get_width()

                        if width > 0:
                            widths[title] = width
                    except Exception:
                        continue

                state["column_widths"] = widths

            try:
                state["window_size"] = [
                    self.get_width(),
                    self.get_height(),
                ]
            except Exception:
                pass
            state["view_mode"] = self.view_mode
            state["show_installed_column"] = bool(
                getattr(self, "show_installed_column", False)
            )

            write_private_json(self._ui_state_path(), state)
        except Exception as error:
            # Saving view state is a convenience, but a failure should not
            # vanish silently: leave an audit line instead of a traceback.
            _log_action(f"UI_STATE_SAVE_FAILED error={error}")

    def restore_ui_state(self):
        state = self.load_ui_state()

        size = state.get("window_size")

        if isinstance(size, list) and len(size) == 2:
            try:
                self.set_default_size(int(size[0]), int(size[1]))
            except Exception:
                pass

        widths = state.get("column_widths", {})

        if isinstance(widths, dict) and hasattr(self, "column_widgets"):
            for title, width in widths.items():
                column = self.column_widgets.get(title)

                if column:
                    try:
                        column.set_fixed_width(int(width))
                    except Exception:
                        continue

        shown = state.get("show_installed_column")
        if isinstance(shown, bool):
            self.columns._set_installed_column_visible(shown)

            try:
                action = self.action_group.lookup_action(
                    "toggle-installed-column"
                )
            except Exception:
                action = None

            if action is not None:
                action.set_state(GLib.Variant.new_boolean(shown))

    def _on_map_once(self, *_args):
        """Re-assert the saved window size the first time the window is shown.

        `restore_ui_state` runs during construction, before the window
        manager has applied its constraints, so the requested size is usually
        ignored. Re-applying it after the first map fixes that.
        """
        if getattr(self, "_map_size_applied", False):
            return
        self._map_size_applied = True
        GLib.idle_add(self._apply_window_size_on_map)

    def _apply_window_size_on_map(self):
        """Apply the stored window size; runs from the main loop."""
        state = self.load_ui_state()
        size = state.get("window_size")

        if not (isinstance(size, list) and len(size) == 2):
            return False

        try:
            width = int(size[0])
            height = int(size[1])
        except (TypeError, ValueError):
            return False

        if width > 0 and height > 0:
            try:
                self.set_default_size(width, height)
            except Exception:
                pass
        return False

    def on_close_request(self, *args):
        self.save_ui_state()
        return False

    def _set_scanning(self, scanning):
        """Show the header spinner only for the duration of a scan."""
        self._scanning = bool(scanning)
        spinner = getattr(self, "scan_spinner", None)
        if spinner is None:
            return

        if scanning:
            spinner.set_visible(True)
            spinner.start()
        else:
            spinner.stop()
            spinner.set_visible(False)

    def _worker_failed(self, what, error):
        """U3: a crashed worker must never leave a modal window behind."""
        if what == "scan":
            self._set_scanning(False)
        # CONCUR-1: the flow's dialog lives on the coordinator — the one
        # place two flows can never fight over.
        dialog = self.coordinator.dialog
        if dialog is not None:
            try:
                dialog.finish_failure(error)
            except Exception:
                try:
                    dialog.close()
                except Exception:
                    pass
        self._finish_flow(self.coordinator.flow, "failed")
        self._release_flow(self.coordinator.flow)
        # The observer re-applied the gate; a scan that is still running
        # (ungated, behind this operation) keeps the refresh dark.
        self.reload_button.set_sensitive(not self._scanning)
        self.marks.update_marked_ui()
        self.show_message(
            "Operation failed",
            f"The {what} failed unexpectedly:\n{error}",
            Gtk.MessageType.ERROR,
        )

    def show_toast(self, message):
        try:
            toast = Adw.Toast.new(message)
            toast.set_timeout(3)
            self.toast_overlay.add_toast(toast)
        except Exception:
            self.show_message(
                "Appector",
                message,
                Gtk.MessageType.INFO,
            )

    def begin_flow(self, kind):
        """A-01: the flow coordinator lives in the controller."""
        return self.flow_ui.begin_flow(kind)

    def _finish_flow(self, flow, outcome, completed=0):
        """A-01: the flow coordinator lives in the controller."""
        return self.flow_ui._finish_flow(flow, outcome, completed)

    def _release_flow(self, expected=None):
        """A-01: the flow coordinator lives in the controller."""
        return self.flow_ui._release_flow(expected)

    def _close_flow_dialog(
        self,
        dialog,
        outcome="ok",
        message="",
        partial=False,
        release=True,
        flow=None,
    ):
        """A-01: the flow coordinator lives in the controller."""
        return self.flow_ui._close_flow_dialog(
            dialog,
            outcome=outcome,
            message=message,
            partial=partial,
            release=release,
            flow=flow,
        )

    def on_filter_items_changed(self, *args):
        """A-01: the empty state lives in the controller."""
        return self.empty_state.on_filter_items_changed(*args)

    def update_empty_state(self):
        """A-01: the empty state lives in the controller."""
        return self.empty_state.update_empty_state()

    def set_scope(self, scope):
        """Switch the sidebar scope selector, keeping state consistent."""
        if scope not in ("all", "apps", "system"):
            return
        if scope == self.scope:
            return

        self.scope = scope
        self.scope_filter._sync_legacy_scope_flags()
        hidden_count = self.scope_filter._unmark_hidden_advanced_items()

        if hidden_count:
            self.show_toast(
                f"{hidden_count} marked item(s) hidden by the scope filter "
                "were unmarked"
            )

        button = getattr(self, "scope_buttons", {}).get(scope)
        if button is not None and not button.get_active():
            button.set_active(True)

    def on_show_log_clicked(self, button=None):
        log_path = self._state_dir() / "actions.log"

        lines = []

        if log_path.exists():
            try:
                lines = log_path.read_text(
                    encoding="utf-8",
                    errors="ignore",
                ).splitlines()

                # Show only the latest 500 lines.
                lines = lines[-500:]
            except Exception:
                lines = ["Failed to read log file."]
        else:
            lines = ["No actions logged yet."]

        dialog = Gtk.Dialog(
            transient_for=self,
            modal=True,
            title="Action Log",
            default_width=720,
            default_height=480,
        )

        dialog.set_resizable(True)

        dialog.add_button("Close", Gtk.ResponseType.CLOSE)

        content = dialog.get_content_area()

        content.set_margin_top(8)
        content.set_margin_bottom(8)
        content.set_margin_start(8)
        content.set_margin_end(8)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        textview = Gtk.TextView()
        textview.set_editable(False)
        textview.set_monospace(True)

        buffer = textview.get_buffer()
        buffer.set_text("\n".join(lines))

        scrolled.set_child(textview)
        content.append(scrolled)

        # G-09: legacy Gtk dialogs are destroyed, not close()d — close()
        # only requests a close and can be intercepted.
        dialog.connect("response", lambda d, response: d.destroy())
        dialog.present()

    def on_check_updates_clicked(self, button=None):
        """A-01: the update workflows live in the controller."""
        self.updates.on_check_updates_clicked(button)

    def on_export_app_list_clicked(self, button=None):
        self.dialogs._show_export_app_list_dialog("csv")

    def on_export_app_list_json_clicked(self, button=None):
        self.dialogs._show_export_app_list_dialog("json")

    def _export_installed_apps(self, path, file_format="csv"):
        """Export the installed app list via the shared exporter (S10).

        Formula-injection escaping, atomic 0600 writes and symlink
        replacement live in `appector.export`, which is testable headless.
        """
        from .export import write_app_export

        try:
            count = write_app_export(path, self.current_apps, file_format)
        except (OSError, ValueError, TypeError) as error:
            self.show_message(
                "Export failed",
                f"Could not save the installed app list:\n{error}",
                Gtk.MessageType.ERROR,
            )
            return

        self.show_message(
            "Export complete",
            f"Exported {count} installed app(s) as {file_format.upper()} "
            f"to:\n{path}",
            Gtk.MessageType.INFO,
        )

    def on_install_clicked(self, button=None, initial_paths=None):
        """A-01: the file-install workflows live in the controller."""
        self.install_files.on_install_clicked(button, initial_paths)

    def open_install_files(self, paths):
        """A-01: routed to the controller (app activation passes files)."""
        self.install_files.open_install_files(paths)

    def start_install_files_batch(
        self,
        deb_paths,
        flatpakref_paths,
        appimage_paths=None,
        user_install=True,
        delete_source=False,
        deb_review=None,
        flow=None,
    ):
        """A-01: kept for the drop handler and the lifecycle tests."""
        return self.install_files.start_install_files_batch(
            deb_paths,
            flatpakref_paths,
            appimage_paths,
            user_install,
            delete_source,
            deb_review,
            flow=flow,
        )

    # ------------------------------------------------------------
    # Actions for context menu
    # ------------------------------------------------------------

    def _setup_css(self):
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

    def _setup_actions(self):
        # Remove previous win group if this method is re-run during development
        try:
            self.insert_action_group("win", None)
        except Exception:
            pass

        self.action_group = Gio.SimpleActionGroup.new()

        installed_action = Gio.SimpleAction.new_stateful(
            "toggle-installed-column",
            None,
            GLib.Variant.new_boolean(False),
        )
        installed_action.connect(
            "change-state", self.columns.on_toggle_installed_column
        )
        self.action_group.add_action(installed_action)

        # ------------------------------------------------------------
        # Context menu / selection actions
        # ------------------------------------------------------------
        def add_context_action(action_name, method_name, enabled=False):
            action = Gio.SimpleAction.new(action_name, None)
            callback = getattr(self, method_name, None)

            if callback:
                action.connect("activate", callback)
            else:
                action.connect(
                    "activate",
                    lambda a, p, n=method_name: self.show_message(
                        "Not available",
                        f"{n} is not implemented yet.",
                        Gtk.MessageType.WARNING,
                    ),
                )

            action.set_enabled(enabled)
            self.action_group.add_action(action)
            setattr(self, f"action_{action_name.replace('-', '_')}", action)

        add_context_action("details", "on_action_details", False)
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
            callback = getattr(self, method_name, None)

            if callback:
                # Most window actions accept no arguments.
                action.connect("activate", lambda a, p, cb=callback: cb())
            else:
                action.connect(
                    "activate",
                    lambda a, p, n=method_name: self.show_message(
                        "Not available",
                        f"{n} is not implemented yet.",
                        Gtk.MessageType.WARNING,
                    ),
                )

            action.set_enabled(True)
            self.action_group.add_action(action)
            setattr(self, f"action_{action_name.replace('-', '_')}", action)

        add_window_action("install", "on_install_clicked")

        add_window_action("cleanup-residuals", "on_cleanup_residuals_clicked")
        add_window_action("check-updates", "on_check_updates_clicked")
        add_window_action("check-appector-updates", "on_check_appector_updates")
        add_window_action("export-app-list", "on_export_app_list_clicked")
        add_window_action("export-app-list-json", "on_export_app_list_json_clicked")

        add_window_action("show-log", "on_show_log_clicked")
        add_window_action("refresh", "on_reload_clicked")

        add_window_action("mark-all", "mark_all_visible")
        add_window_action("clear-marks", "clear_all_marks")

        add_window_action("toggle-search", "_focus_search")
        add_window_action("shortcuts", "show_shortcuts_window")
        add_window_action("about", "show_about_dialog")

        # Scope shortcuts need a distinct action per scope, because an
        # accelerator is bound to an action rather than to a parameter.
        for scope, (action_name, _accel) in _SCOPE_ACTIONS.items():
            action = Gio.SimpleAction.new(action_name, None)
            action.connect(
                "activate",
                lambda _a, _p, selected=scope: self.set_scope(selected),
            )
            action.set_enabled(True)
            self.action_group.add_action(action)
            setattr(self, f"action_{action_name.replace('-', '_')}", action)

        # ------------------------------------------------------------
        # Insert action group
        # ------------------------------------------------------------
        self.insert_action_group("win", self.action_group)

        # ------------------------------------------------------------
        # Keyboard shortcuts
        # ------------------------------------------------------------
        app = self.get_application()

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



    def on_sidebar_toggle_btn_toggled(self, button):
        if hasattr(self, "sidebar_revealer"):
            self.sidebar_revealer.set_reveal_child(button.get_active())

    def _setup_context_menu(self):
        empty_model = Gio.Menu()

        self.context_popover = Gtk.PopoverMenu.new_from_model(empty_model)
        self.context_popover.set_parent(self.column_view)
        self.context_popover.set_autohide(True)

        # G-09: the grid view gets its own popover, anchored to itself —
        # a popover is bound to one parent widget, so sharing one would
        # make the menu open in the wrong view.
        self.grid_context_popover = Gtk.PopoverMenu.new_from_model(empty_model)
        self.grid_context_popover.set_parent(self.grid_view)
        self.grid_context_popover.set_autohide(True)

        for popover in (self.context_popover, self.grid_context_popover):
            try:
                popover.set_has_arrow(True)
            except AttributeError:
                pass

        for view in (self.column_view, self.grid_view):
            right_click = Gtk.GestureClick.new()
            right_click.set_button(3)
            right_click.connect("released", self.on_right_click_released, view)
            view.add_controller(right_click)

    def build_context_menu_model(self):
        """A-01: the context-menu model lives in the controller."""
        return self.context_menu.build_context_menu_model()

    def update_context_menu_state(self):
        """A-01: the context-menu state lives in the controller."""
        return self.context_menu.update_context_menu_state()

    def show_about_dialog(self):
        """A-01: the about builder lives in the controller."""
        return self.dialogs.show_about_dialog()

    def on_check_appector_updates(self):
        # CONCUR-1: the check is a flow like any other; the button goes
        # dark through the coordinator observer, not by hand here.
        flow = self.begin_flow("appector update check")
        if flow is None:
            return
        self.show_toast("Checking for Appector updates…")
        run_async(
            lambda: self._check_appector_updates_worker(flow),
            on_error=lambda error: self._worker_failed(
                "Appector update check", error
            ),
            name="appector-update-check",
        )

    def _check_appector_updates_worker(self, flow):
        try:
            result = check_for_update(__version__)
            GLib.idle_add(self._show_appector_update_result, flow, result, None)
        except (RuntimeError, ValueError, OSError) as error:
            GLib.idle_add(
                self._show_appector_update_result, flow, None, str(error)
            )

    def _show_appector_update_result(self, flow, result, error):
        # Terminal first: the gate may only open from a finished flow.
        self._finish_flow(flow, "failed" if error else "ok")
        self._release_flow(flow)
        if error:
            self.show_message(
                "Could not check for updates",
                error,
                Gtk.MessageType.ERROR,
            )
        elif result["available"]:
            version = result["version"]
            # G-09: an Adw alert instead of the mixed Gtk.MessageDialog.
            dialog = Adw.AlertDialog.new(
                f"Appector {version} is available",
                (
                    f"Open the release page to download "
                    f"appector_{version}_all.deb and SHA256SUMS.\n\n"
                    "Install the upgrade with:\n"
                    f"    sudo apt install ./appector_{version}_all.deb\n\n"
                    "Use apt rather than Ubuntu Software Center: a release .deb "
                    "is not registered as an APT source, so Software Center "
                    "reports the installed Appector as \"already installed\" "
                    "instead of offering the upgrade.\n\n"
                    "Verify the download first:\n"
                    "    sha256sum --check SHA256SUMS"
                ),
            )
            dialog.add_response("close", "Close")
            dialog.add_response("open", "Open Release")
            dialog.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("close")
            dialog.set_close_response("close")
            dialog.connect(
                "response", self._on_appector_update_dialog_response, result["url"]
            )
            dialog.present(self)
        else:
            self.show_toast("Appector is up to date.")
        return GLib.SOURCE_REMOVE

    def _on_appector_update_dialog_response(self, dialog, response, release_url):
        # Adw closes the alert itself when a response is chosen.
        if response != "open":
            return

        try:
            Gio.AppInfo.launch_default_for_uri(release_url, None)
        except GLib.Error as error:
            self.show_message(
                "Could not open release page",
                str(error),
                Gtk.MessageType.ERROR,
            )


    def _focus_search(self):
        if hasattr(self, "sidebar_toggle_btn") and not self.sidebar_toggle_btn.get_active():
            self.sidebar_toggle_btn.set_active(True)

        if hasattr(self, "sidebar_revealer"):
            self.sidebar_revealer.set_reveal_child(True)

        GLib.idle_add(self._grab_search_focus_idle)

    def _grab_search_focus_idle(self):
        if hasattr(self, "search_entry"):
            self.search_entry.grab_focus()
        return False

    def show_shortcuts_window(self):
        """A-01: the shortcuts builder lives in the controller."""
        return self.dialogs.show_shortcuts_window()

    def _build_sidebar(self):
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
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_hexpand(True)
        self.search_entry.set_placeholder_text("Search apps")
        _set_accessible_label(self.search_entry, "Search installed apps")
        self.search_entry.connect("search-changed", self.filtering.on_search_changed)
        content_box.append(self.search_entry)

        # 2. FILTER
        filter_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        filter_label = Gtk.Label(label="FILTER")
        filter_label.add_css_class("sidebar-group-label")
        filter_label.set_xalign(0.0)
        filter_box.append(filter_label)

        self.marked_only_toggle = Gtk.ToggleButton(label="Marked only")
        self.marked_only_toggle.set_tooltip_text(
            "Show only apps marked for removal"
        )
        self.marked_only_toggle.connect("toggled", self.filtering.on_marked_only_toggled)
        filter_box.append(self.marked_only_toggle)

        self.duplicates_only_toggle = Gtk.ToggleButton(label="Duplicates only")
        self.duplicates_only_toggle.set_tooltip_text(
            "Show only apps installed more than once"
        )
        self.duplicates_only_toggle.connect("toggled", self.filtering.on_duplicates_only_toggled)
        filter_box.append(self.duplicates_only_toggle)

        # One scope selector replaces the previous pair of independent
        # "Show system items" / "System items only" toggles, which could be
        # active at the same time and produced a confusing empty list.
        scope_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scope_label = Gtk.Label(label="SCOPE")
        scope_label.add_css_class("sidebar-group-label")
        scope_label.set_xalign(0.0)

        self.scope_buttons = {}
        scope_group = None
        for scope in ("all", "apps", "system"):
            button = Gtk.ToggleButton(label=scope.capitalize())
            button.set_hexpand(True)
            button.connect("toggled", self.scope_filter.on_scope_toggled, scope)
            if scope_group is None:
                scope_group = button
            else:
                button.set_group(scope_group)
            self.scope_buttons[scope] = button

        self.scope_buttons["all"].set_active(True)
        self.scope_buttons["all"].set_tooltip_text(
            "Show installed applications and system items"
        )
        self.scope_buttons["apps"].set_tooltip_text(
            "Show applications only; hide runtimes, components, and "
            "residual configurations"
        )
        self.scope_buttons["system"].set_tooltip_text(
            "Show system items only: runtimes, components, and residual "
            "configurations"
        )

        scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        scope_row.set_homogeneous(True)
        for scope in ("all", "apps", "system"):
            scope_row.append(self.scope_buttons[scope])
        scope_row.add_css_class("linked")

        # U9: per-manager filter chips; counts refresh with every scan.
        manager_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        manager_label = Gtk.Label(label="PACKAGE SOURCE")
        manager_label.add_css_class("sidebar-group-label")
        manager_label.set_xalign(0.0)
        manager_box.append(manager_label)

        self.manager_filter_buttons = {}
        self.active_manager_filters = set()
        for manager in ("APT", "Snap", "Flatpak", "AppImage", "Manual", "Leftover"):
            chip = Gtk.ToggleButton(label=f"{manager} (0)")
            chip.set_tooltip_text(f"Show only {manager} items")
            chip.connect("toggled", self.filtering.on_manager_filter_toggled, manager)
            self.manager_filter_buttons[manager] = chip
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

        self.mark_all_button = Gtk.Button(
            label="Mark all",
            icon_name="list-add-symbolic",
        )
        self.mark_all_button.set_action_name("win.mark-all")
        self.mark_all_button.set_tooltip_text(
            "Mark every currently visible app that is allowed to be removed"
        )
        selection_btns.append(self.mark_all_button)

        self.clear_all_marks_button = Gtk.Button(
            label="Clear",
            icon_name="edit-clear-all-symbolic",
        )
        self.clear_all_marks_button.set_action_name("win.clear-marks")
        self.clear_all_marks_button.set_tooltip_text("Remove every mark")
        selection_btns.append(self.clear_all_marks_button)

        selection_box.append(selection_btns)
        content_box.append(selection_box)

        scrolled.set_child(content_box)
        sidebar_box.append(scrolled)

        revealer = Gtk.Revealer()
        revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_RIGHT)
        revealer.set_reveal_child(True)
        revealer.set_child(sidebar_box)

        return revealer

    def on_cleanup_residuals_clicked(self, button=None):
        """A-01: the purge/residuals UI lives in the controller."""
        return self.maintenance.on_cleanup_residuals_clicked(button)

    def on_view_mode_toggled(self, button, mode):
        """A-01: the grid card view lives in the controller."""
        return self.grid_ui.on_view_mode_toggled(button, mode)

    def on_activate(self, column_view, position):
        """A-01: the column builders live in the controller."""
        return self.columns.on_activate(column_view, position)

    def on_check_toggled(self, check, item):
        """A-01: the column builders live in the controller."""
        return self.columns.on_check_toggled(check, item)

    def _apply_mark_state(self, items=None):
        """A-01: the column builders live in the controller."""
        return self.columns._apply_mark_state(items)

    def on_right_click_released(self, gesture, n_press, x, y, view=None):
        """A-01: the context menu lives in the controller."""
        return self.context_menu.on_right_click_released(
            gesture, n_press, x, y, view=view
        )

    def on_action_details(self, action, param):
        """A-01: the context menu lives in the controller."""
        return self.context_menu.on_action_details(action, param)

    def on_action_mark_selected(self, action, param):
        """A-01: the context menu lives in the controller."""
        return self.context_menu.on_action_mark_selected(action, param)

    def on_action_unmark_selected(self, action, param):
        """A-01: the context menu lives in the controller."""
        return self.context_menu.on_action_unmark_selected(action, param)

    def on_action_remove_marked(self, action, param):
        """A-01: the context menu lives in the controller."""
        return self.context_menu.on_action_remove_marked(action, param)

    def get_selected_items(self):
        """A-01: selection bookkeeping lives in the controller."""
        return self.selection_ui.get_selected_items()

    def on_reload_clicked(self, button=None, gated=True):
        """A-01: the scanning workflow lives in the controller."""
        return self.scanning.on_reload_clicked(button, gated=gated)

    def reload(self):
        """A-01: the scanning workflow lives in the controller."""
        return self.scanning.reload()

    def populate_apps(self, apps, source_status=None, flow=None):
        """A-01: the scanning workflow lives in the controller."""
        return self.scanning.populate_apps(
            apps, source_status, flow=flow
        )

    # ------------------------------------------------------------
    # Mark persistence
    # ------------------------------------------------------------

    def _state_dir(self):
        # Single definition shared with the activity log and purge backups.
        return state_dir()

    def on_mark_clicked(self, button=None):
        """A-01: the marking workflow lives in the controller."""
        return self.marks.on_mark_clicked(button)

    def on_unmark_clicked(self, button=None):
        """A-01: the marking workflow lives in the controller."""
        return self.marks.on_unmark_clicked(button)

    def save_marked_keys(self):
        """A-01: mark persistence lives in the controller."""
        return self.marks.save_marked_keys()

    def on_action_mark_all_visible(self, action, param):
        self.marks.mark_all_visible()

    def on_action_unmark_all_visible(self, action, param):
        # G-05: the action was registered but had no handler, so activating
        # it only produced "not implemented yet".
        self.marks.unmark_all_visible()

    def on_action_clear_all_marks(self, action, param):
        self.marks.clear_all_marks()

    # ------------------------------------------------------------
    # Scope filter
    # ------------------------------------------------------------

    def on_remove_marked_clicked(self, button=None):
        """A-01: the batch-removal workflow lives in the controller."""
        self.removal.on_remove_marked_clicked(button)

    def _shorten_text(self, text, limit=2500):
        if not text:
            return ""

        text = str(text)

        if len(text) <= limit:
            return text

        return text[:limit] + "\n…"


    # ------------------------------------------------------------
    # Message dialog helper
    # ------------------------------------------------------------

    def show_message(self, title, message, message_type=None):
        """A-01: the alert builders live in the controller."""
        return self.dialogs.show_message(title, message, message_type)

    def _show_confirm_dialog(
        self,
        title,
        message,
        confirm_label,
        on_confirm_callback,
        *callback_args,
        on_decline=None,
    ):
        """A-01: the alert builders live in the controller."""
        return self.dialogs._show_confirm_dialog(
            title,
            message,
            confirm_label,
            on_confirm_callback,
            *callback_args,
            on_decline=on_decline,
        )

