
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Gtk, Adw, Gio, GLib

from . import settings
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
from .ui.controllers.backup import BackupController
from .ui.controllers.scanning import ScanningController
from .ui.controllers.columns import ColumnsController
from .ui.controllers.context_menu import ContextMenuController
from .ui.controllers.grid_view import GridViewController
from .ui.controllers.flow import FlowController
from .ui.controllers.empty_state import EmptyStateController
from .ui.controllers.storage_health_page import StorageHealthPageController
from .ui.controllers.chrome import ChromeController
from .ui.controllers.auto_updates import AutoUpdateController
from .ui.controllers.auto_backup import AutoBackupController
from .flow import FlowCoordinator
from ._proc import state_dir
from .ui.a11y import _set_accessible_label
from .ui.settings_dialog import SettingsDialog
from .ui.shutdown import ShutdownCoordinator
from .ui.ui_state import UiState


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
        # Phase 2 (R2 step 5): "Has updates" filter + the id set from the
        # last check, published by AutoUpdateController.apply_report.
        self.updates_only = False
        self.update_ids = set()
        self.scope = "all"
        # Phase 6 (R2): per-source scan status from the last scan.
        self.scan_source_status = None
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
        # §14 N-6: the storage-health Tools page (built with the stack).
        self.storage_health_page = StorageHealthPageController(self)
        # A-01 seam 23: the persisted UI state.
        self.ui_state = UiState(self)
        # A-01 seam 25: the static chrome builders (CSS, actions,
        # sidebar, context-menu popovers).
        self.chrome = ChromeController(self)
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
        # P2/R4 §3.4: one place decides close/quit while a flow runs.
        self.shutdown = ShutdownCoordinator(self)
        # A-01: workflows leave window.py one controller at a time; the
        # leftover purge was the first seam (it owns its pending keys).
        self.maintenance = MaintenanceController(self)
        # A-01 seam 3: the marked-batch removal workflow.
        self.removal = RemovalController(self)
        # A-01 seam 4: the update-check / update-installation workflows.
        self.updates = UpdatesController(self)
        # A-01 seam 5: the deb/flatpakref/AppImage file-install batch.
        self.install_files = InstallFilesController(self)
        self.backup = BackupController(self)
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
        self.view_mode = self.ui_state.load_ui_state().get("view_mode", "table")
        if self.view_mode not in {"table", "grid"}:
            self.view_mode = "table"

        self.chrome.setup_css()
        self.chrome.setup_actions()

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

        # Column chooser beside the view toggles: which columns you see
        # is display mode, like table/grid (§14 N-1). The popover shell
        # exists now; its check buttons are filled by
        # ``columns.populate_chooser`` once the saved layout is applied.
        self.columns_button = Gtk.MenuButton(
            icon_name="view-column-symbolic",
            tooltip_text="Columns",
        )
        _set_accessible_label(self.columns_button, "Columns")
        self.columns_button.set_popover(self.columns.build_column_chooser())
        header.pack_start(self.columns_button)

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
        # Quick access to the two Tools destinations users reach for
        # most: both are action-linked, so they share the menu items'
        # behaviour and the shortcuts bound to the same actions.
        # ------------------------------------------------------------
        self.storage_health_button = Gtk.Button(
            icon_name="drive-harddisk-symbolic",
            tooltip_text="Storage health…",
        )
        _set_accessible_label(self.storage_health_button, "Storage health")
        self.storage_health_button.add_css_class("flat")
        self.storage_health_button.set_action_name("win.storage-health")
        header.pack_end(self.storage_health_button)

        self.cleanup_button = Gtk.Button(
            icon_name="edit-clear-all-symbolic",
            tooltip_text="Clean up…",
        )
        _set_accessible_label(self.cleanup_button, "Clean up")
        self.cleanup_button.add_css_class("flat")
        self.cleanup_button.set_action_name("win.clean-package-cache")
        header.pack_end(self.cleanup_button)

        # ------------------------------------------------------------
        # Primary menu
        # ------------------------------------------------------------
        primary_menu_model = Gio.Menu()

        # Direct actions: the things a user reaches for most often. The
        # rest are grouped into submenus below so the popover stays short.
        direct_section = Gio.Menu()
        direct_section.append("Install apps…", "win.install")
        direct_section.append("Installed app updates…", "win.check-updates")
        primary_menu_model.append_section(None, direct_section)

        # Grouped secondary actions. Three small submenus replace the old
        # five labelled sections (Maintenance, Updates, Export, Backup,
        # Tools) without dropping any action.
        export_menu = Gio.Menu()
        export_menu.append("Export as CSV…", "win.export-app-list")
        export_menu.append("Export as JSON…", "win.export-app-list-json")

        backup_menu = Gio.Menu()
        backup_menu.append("Create backup…", "win.create-backup")
        backup_menu.append("Restore from backup…", "win.restore-backup")

        tools_menu = Gio.Menu()
        tools_menu.append("Refresh package sources…", "win.refresh-apt-lists")
        tools_menu.append("Clean up…", "win.clean-package-cache")
        tools_menu.append("Storage health…", "win.storage-health")
        tools_menu.append("Enable APT repository…", "win.enable-apt-repo")
        tools_menu.append("Activity Log", "win.show-log")
        tools_menu.append("Keyboard Shortcuts", "win.shortcuts")

        grouped_section = Gio.Menu()
        grouped_section.append_submenu("Export", export_menu)
        grouped_section.append_submenu("Backup", backup_menu)
        grouped_section.append_submenu("Tools", tools_menu)
        primary_menu_model.append_section(None, grouped_section)

        tail_section = Gio.Menu()
        # Settings before About: it edits the app, About only describes it.
        tail_section.append("Settings…", "win.settings")
        tail_section.append("About Appector", "win.about")
        tail_section.append("Quit", "app.quit")
        primary_menu_model.append_section(None, tail_section)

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
        source_column = self.columns.create_column(
            "Origin", "source", expand=False
        )
        manager_column = self.columns.create_manager_column()
        version_column = self.columns.create_column(
            "Version", "version", expand=False
        )
        updates_column = self.columns.create_updates_column()

        self.installed_column = self.columns.create_column(
            "Installed",
            "installed_at",
            expand=False,
        )

        for column in [
            marked_column,
            name_column,
            source_column,
            manager_column,
            version_column,
            updates_column,
            self.installed_column,
        ]:
            self.column_view.append_column(column)

        self.column_widgets = {
            "marked": marked_column, "name": name_column, "source": source_column,
            "manager": manager_column, "version": version_column,
            "updates": updates_column,
            "installed": self.installed_column,
        }

        # The last visible column fills the rest of the window.
        self.columns.sync_last_column_expand()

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

        # The default ordering is in place first, then the saved layout
        # (§14 N-1): a saved sort beats the default, and hidden/narrow
        # columns come back exactly as the user arranged them.
        self.ui_state.restore_ui_state()

        # The chooser starts from the restored state, not from defaults.
        self.columns.populate_chooser()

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

        self.chrome.setup_context_menu()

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
        # §14 N-6: the third page is the Tools dashboard; the menu
        # action and the empty-state guard both key off this name.
        self.main_stack.add_named(self.storage_health_page.build(), "health")
        self.filter_model.connect("items-changed", self.on_filter_items_changed)

        # Sidebar
        self.sidebar_revealer = self.chrome.build_sidebar()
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
        #
        # AdwBanner has one action button and no close button of its own,
        # so the dismiss affordance is an overlay at the left edge: the
        # banner keeps owning its responsive layout (centred title,
        # Details at the right), and the close (x) hides the message until the
        # message itself changes — remembered in ui.json, so the same
        # warning does not come back on the next launch either.
        self.scan_banner = Adw.Banner()
        self.scan_banner.set_button_label("Details")
        self.scan_banner.connect(
            "button-clicked", self.scanning.on_scan_banner_details
        )
        scan_banner_overlay = Gtk.Overlay()
        scan_banner_overlay.set_child(self.scan_banner)
        scan_banner_dismiss = Gtk.Button(icon_name="window-close-symbolic")
        scan_banner_dismiss.add_css_class("flat")
        scan_banner_dismiss.set_halign(Gtk.Align.START)
        scan_banner_dismiss.set_valign(Gtk.Align.CENTER)
        scan_banner_dismiss.set_margin_start(6)
        scan_banner_dismiss.set_tooltip_text("Hide this warning")
        _set_accessible_label(scan_banner_dismiss, "Hide this warning")
        scan_banner_dismiss.connect(
            "clicked", self.scanning.dismiss_scan_banner
        )
        scan_banner_overlay.add_overlay(scan_banner_dismiss)
        # Kept for the lifecycle test: the close (x) is the banner's only
        # dismiss affordance (AdwBanner itself has none).
        self.scan_banner_dismiss_button = scan_banner_dismiss
        # The overlay *is* the banner's row, so it hides with it: while
        # only the inner revealer collapsed, the close (x) stayed behind,
        # floating where the warning used to be.
        self.scan_banner_overlay = scan_banner_overlay
        scan_banner_overlay.set_visible(self.scan_banner.get_revealed())
        self.scan_banner.connect(
            "notify::revealed",
            lambda banner, *_args: self.scan_banner_overlay.set_visible(
                banner.get_revealed()
            ),
        )

        # Phase 2: the background update check's result sits below the
        # scan banner, so a scan problem never hides an update offer.
        # The controller is built with the banner it drives, and restores
        # the persisted count from the previous run (badge survives a
        # restart, R4 §5.1 step 8).
        self.updates_banner = Adw.Banner()
        self.updates_banner.set_button_label("Review")
        self.updates_banner.connect(
            "button-clicked", self.updates.on_updates_banner_clicked
        )

        # Roadmap 5.2: a newer Appector in the signed APT repository gets
        # its own banner; the Update button routes through the existing
        # apt-upgrade helper, so no new privileged surface appears here.
        self.self_update_banner = Adw.Banner()
        self.self_update_banner.set_button_label("Update")
        self.self_update_banner.connect(
            "button-clicked", self.updates.on_self_update_banner_clicked
        )
        self.auto_updates = AutoUpdateController(self)
        self.auto_updates.restore()
        self.auto_backup = AutoBackupController(self)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(header)
        outer.append(scan_banner_overlay)
        outer.append(self.updates_banner)
        outer.append(self.self_update_banner)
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

        # Phase 5.3: show cached scan results instantly, then refresh in
        # the background. If no valid cache exists, the initial scan below
        # provides the results.
        cached = self.scanning.try_load_cache()
        if cached is not None:
            apps, source_status = cached
            self.scanning.populate_apps(apps, source_status, flow=None)

        self.scanning.on_reload_clicked(self.reload_button)

    def save_ui_state(self):
        """A-01: the persisted UI state lives in the module."""
        return self.ui_state.save_ui_state()

    def _on_map_once(self, *_args):
        """A-01: the map-time size restore lives in the UI-state module."""
        return self.ui_state.on_map_once(*_args)

    def _apply_window_size_on_map(self):
        """A-01: the map-time size restore lives in the UI-state module."""
        return self.ui_state.apply_window_size_on_map()

    def on_close_request(self, *args):
        # P2/R4 §3.4: while an operation holds the gate, the shutdown
        # coordinator owns the decision (keep open / cancel and exit) and
        # the close is blocked until it finishes the shutdown itself.
        if self.shutdown.handle_close_request():
            return True
        self.save_ui_state()
        return False

    def _set_scanning(self, scanning):
        """A-01: the scan spinner lives in the controller."""
        return self.scanning._set_scanning(scanning)

    def _worker_failed(self, what, error):
        """A-01: crashed-worker recovery lives in the flow controller."""
        return self.flow_ui._worker_failed(what, error)

    def show_toast(self, message):
        """A-01: the toast overlay lives in the dialog controller."""
        return self.dialogs.show_toast(message)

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
        """A-01: the scope switchboard lives in the scope controller."""
        return self.scope_filter.set_scope(scope)

    def on_show_log_clicked(self, button=None):
        """A-01: the activity-log dialog lives in the dialog controller."""
        return self.dialogs.on_show_log_clicked(button)

    def on_check_updates_clicked(self, button=None):
        """A-01: the update workflows live in the controller."""
        self.updates.on_check_updates_clicked(button)

    def on_export_app_list_clicked(self, button=None):
        self.dialogs._show_export_app_list_dialog("csv")

    def on_export_app_list_json_clicked(self, button=None):
        self.dialogs._show_export_app_list_dialog("json")

    def on_create_backup_clicked(self, button=None):
        """A-01: the backup workflow lives in its controller (roadmap §6)."""
        self.backup.on_create_backup_clicked(button)

    def on_restore_backup_clicked(self, button=None):
        """A-01: the restore workflow lives in its controller (roadmap §6)."""
        self.backup.on_restore_backup_clicked(button)

    def on_enable_apt_repo_clicked(self, button=None):
        """Roadmap Phase 6, item 6.4f: lives in the maintenance controller."""
        self.maintenance.on_enable_apt_repo_clicked(button)

    def _export_installed_apps(self, path, file_format="csv"):
        """A-01: the export write + report lives in the dialog controller."""
        return self.dialogs._export_installed_apps(path, file_format)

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
        flatpak_bundle_paths=None,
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
            flatpak_bundle_paths,
            user_install,
            delete_source,
            deb_review,
            flow=flow,
        )

    # ------------------------------------------------------------
    # Actions for context menu
    # ------------------------------------------------------------

    def on_sidebar_toggle_btn_toggled(self, button):
        if hasattr(self, "sidebar_revealer"):
            self.sidebar_revealer.set_reveal_child(button.get_active())

    def build_context_menu_model(self):
        """A-01: the context-menu model lives in the controller."""
        return self.context_menu.build_context_menu_model()

    def update_context_menu_state(self):
        """A-01: the context-menu state lives in the controller."""
        return self.context_menu.update_context_menu_state()

    def show_about_dialog(self):
        """A-01: the about builder lives in the controller."""
        return self.dialogs.show_about_dialog()

    # ------------------------------------------------------------
    # Settings (roadmap phase 1)
    # ------------------------------------------------------------

    def open_settings(self):
        """Show the Settings dialog (auto-check toggles and interval)."""
        SettingsDialog(on_change=self._on_settings_changed).present(self)

    def _on_settings_changed(self):
        """Refresh whatever derives from the settings after a write.

        The dialog has already persisted the new values, so this is only
        about the UI: an interval or toggle change re-arms the background
        check now instead of waiting for the next scan (phase 2), the
        self-update timer re-arms with it (roadmap 5.2), and the banner
        refresh rides on the same hook.
        """
        self.auto_updates.schedule()
        self.auto_updates.schedule_self()
        self.auto_backup.schedule()

    def on_refresh_package_sources(self):
        """A-01/phase 2: the privileged list refresh lives in updates."""
        return self.updates.on_refresh_package_sources()

    def show_update_notice(self):
        """The one-time informational notice about background checks (13.8).

        Both checks are on by default now, so the first launch *informs*
        instead of asking for consent. The notice is recorded as shown
        before it is presented: closing the window is not a reset, and the
        user can turn checks off later from Settings…. Called from
        ``do_activate`` rather than the map handler so it runs once per
        launch with a mapped window to present on, and never from the
        tests' direct window construction.
        """
        values = settings.current()
        if values.get("auto_check_opt_in_shown"):
            return
        settings.update(auto_check_opt_in_shown=True)

        alert = Adw.AlertDialog.new(
            "Background update checks are on",
            "Appector periodically checks whether updates are available for "
            "your installed apps and for Appector itself. Nothing is "
            "downloaded or installed without your confirmation.\n\n"
            "You can turn these checks off at any time in Settings…",
        )
        alert.add_response("ok", "OK")
        alert.set_default_response("ok")
        alert.set_close_response("ok")
        alert.connect("response", self._on_update_notice_response)
        alert.present(self)

    def _on_update_notice_response(self, _alert, _response):
        # Informational only: dismissing the notice must never change the
        # default-on checks (roadmap 13.8).
        return

    def on_check_appector_updates(self):
        """A-01: the self-update workflow lives in the controller."""
        return self.updates.on_check_appector_updates()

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

    def on_cleanup_residuals_clicked(self, button=None):
        """A-01: the purge/residuals UI lives in the controller."""
        return self.maintenance.on_cleanup_residuals_clicked(button)

    def on_package_cleanup_clicked(self, button=None):
        """Roadmap §13.4/§13.5: the built-in cleaners live in the controller."""
        return self.maintenance.on_package_cleanup_clicked(button)

    def on_app_leftovers_clicked(self, button=None):
        """Roadmap §13.6: folders of uninstalled apps live in the controller."""
        return self.maintenance.on_app_leftovers_clicked(button)

    def on_storage_health_clicked(self, button=None):
        """§14 N-6: the Tools menu opens the storage-health dashboard."""
        return self.storage_health_page.open()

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

    def on_action_view_changelog(self, action, param):
        """N-12: the changelog pane lives in the context menu too."""
        return self.context_menu.on_action_view_changelog(action, param)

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

    def mark_all_visible(self):
        """The sidebar "Mark all" button and Ctrl+A call this."""
        return self.marks.mark_all_visible()

    def clear_all_marks(self):
        """The sidebar "Clear" button and Ctrl+Shift+A call this."""
        return self.marks.clear_all_marks()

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
        """A-01: display truncation lives in the dialog controller."""
        return self.dialogs.shorten_text(text, limit)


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

