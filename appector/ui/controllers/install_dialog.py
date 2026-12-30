"""Install dialog wiring + handlers (A-01 extraction).

The window used to spread this over fourteen methods: building and
presenting the install dialog (with the Flathub cache warmed off the
GTK thread), the drop targets and path classification, the installer
dialog's path setter, the mode/batch/state handlers, the dialog state
refresh shared with the flatpak flows, and the response routing that
decides between Flathub remote setup, a flatpak install, a deb /
flatpakref / AppImage batch, or nothing. It lives here now (R2 of the
Phase 5 plan) and reaches the window only through ``self.window`` for
the shared services: the other install controllers, the main window's
drop entry point, and the toast helper.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from pathlib import Path

from gi.repository import Gdk, Gtk

from ...managers.flatpak import (
    extract_flathub_app_id,
    flathub_remote_exists,
    parse_flatpak_app_inputs,
)
from ...install_paths import classify_install_paths
from ..tasks import run_async


class InstallDialogController:
    """Owns the install dialog end to end (builder wiring → routing)."""

    def __init__(self, window):
        self.window = window


    def show_install_dialog(self, button=None, initial_paths=None):
        """U4: the install dialog is built in ui/install_dialog.py."""
        from ..install_dialog import build_install_dialog

        dialog = build_install_dialog(
            self.window,
            on_browse=self.window.install_files.on_flatpakref_browse_clicked,
            on_response=self.on_flatpak_install_response,
            on_mode_changed=self.on_flatpak_install_mode_changed,
            on_state_changed=self.on_flatpak_install_state_changed,
            on_batch_text_changed=self.on_flatpak_batch_text_changed,
            on_batch_expander_changed=self.on_flatpak_batch_expander_changed,
            add_drop_target=lambda dialog: self._add_file_drop_target(
                dialog, self.on_installer_files_dropped, dialog
            ),
            set_paths=self._set_installer_dialog_paths,
            update_state=self.update_flatpak_install_dialog_state,
            initial_paths=initial_paths,
        )
        # A plain Gtk.Dialog: present() takes no parent argument.
        dialog.present()

        # G-01: warm the Flathub cache off the GTK thread, so the first
        # keystroke in the dialog does not run `flatpak remotes` inline.
        run_async(
            self._warm_flathub_remote_cache,
            on_error=lambda error: None,
            name="flathub-remote-warmup",
        )

    @staticmethod
    def _warm_flathub_remote_cache():
        for user_install in (True, False):
            flathub_remote_exists(user_install)

    def _add_file_drop_target(self, widget, callback, *user_data):
        if not hasattr(Gtk, "DropTarget") or not hasattr(Gdk, "FileList"):
            return

        target = Gtk.DropTarget.new(Gdk.FileList.__gtype__, Gdk.DragAction.COPY)
        target.connect("drop", callback, *user_data)
        widget.add_controller(target)

    @staticmethod
    def _paths_from_file_list(file_list):
        if not isinstance(file_list, Gdk.FileList):
            return []

        paths = []
        for file in file_list.get_files():
            path = file.get_path()
            if path:
                paths.append(path)
        return paths

    @staticmethod
    def _classify_install_paths(paths):
        return classify_install_paths(paths)

    def on_main_files_dropped(self, target, file_list, x, y):
        paths = self._paths_from_file_list(file_list)
        if not paths:
            return False

        deb_paths, flatpakref_paths, appimage_paths, flatpak_bundle_paths, unsupported = self._classify_install_paths(paths)
        if unsupported:
            self.window.show_message(
                "Unsupported dropped files",
                "Drop .deb packages, .flatpakref files, .flatpak bundles, "
                "and/or .AppImage files.",
                Gtk.MessageType.WARNING,
            )
            return False

        self.window.on_install_clicked(
            initial_paths=(
                deb_paths
                + flatpakref_paths
                + appimage_paths
                + flatpak_bundle_paths
            )
        )
        return True

    def on_installer_files_dropped(self, target, file_list, x, y, dialog):
        paths = self._paths_from_file_list(file_list)
        if not paths:
            return False

        deb_paths, flatpakref_paths, appimage_paths, flatpak_bundle_paths, unsupported = self._classify_install_paths(paths)
        if unsupported:
            dialog.status_label.set_label(
                "Drop only .deb, .flatpakref, .flatpak, or .AppImage files."
            )
            return False

        self._set_installer_dialog_paths(
            dialog,
            deb_paths
            + flatpakref_paths
            + appimage_paths
            + flatpak_bundle_paths,
        )
        dialog.mode_ref_button.set_active(True)
        return True

    def _set_installer_dialog_paths(self, dialog, paths):
        dialog.flatpakref_paths = list(dict.fromkeys(paths))
        dialog._setting_file_entry = True
        if len(dialog.flatpakref_paths) == 1:
            dialog.file_entry.set_text(dialog.flatpakref_paths[0])
        else:
            dialog.file_entry.set_text(
                f"{len(dialog.flatpakref_paths)} installation files selected"
            )
        dialog._setting_file_entry = False
        self.update_flatpak_install_dialog_state(dialog)

    def on_flatpak_install_mode_changed(self, button, dialog):
        self.update_flatpak_install_dialog_state(dialog)

    def on_flatpak_batch_text_changed(self, buffer, dialog):
        self.update_flatpak_install_dialog_state(dialog)

    def on_flatpak_batch_expander_changed(self, expander, param, dialog):
        self.update_flatpak_install_dialog_state(dialog)

    def on_flatpak_install_state_changed(self, widget, dialog):
        if isinstance(widget, Gtk.Entry):
            if not getattr(dialog, "_setting_file_entry", False):
                dialog.flatpakref_paths = []

        self.update_flatpak_install_dialog_state(dialog)

    def update_flatpak_install_dialog_state(self, dialog):
        if not hasattr(dialog, "mode_id_button"):
            return

        mode_id = dialog.mode_id_button.get_active()

        dialog.id_box.set_visible(mode_id)
        dialog.ref_box.set_visible(not mode_id)

        user_install = dialog.user_check.get_active()
        busy = getattr(dialog, "_busy", False)

        install_enabled = False
        add_enabled = False
        status = ""

        if hasattr(dialog, "delete_source_check"):
            dialog.delete_source_check.set_visible(not mode_id)

        dialog.batch_expander.set_visible(mode_id)

        if mode_id:
            dialog.user_check.set_visible(True)
            batch_mode = dialog.batch_expander.get_expanded()
            dialog.id_label.set_visible(not batch_mode)
            dialog.id_entry.set_visible(not batch_mode)

            value = dialog.id_entry.get_text().strip()
            app_id = extract_flathub_app_id(value) or value

            batch_buffer = dialog.batch_text_view.get_buffer()
            batch_start, batch_end = batch_buffer.get_bounds()
            batch_text = batch_buffer.get_text(batch_start, batch_end, True)
            batch_ids, batch_issues = parse_flatpak_app_inputs(batch_text)

            try:
                flathub_exists = flathub_remote_exists(user_install)
            except Exception:
                flathub_exists = False

            scope_name = "user" if user_install else "system"

            if batch_mode:
                invalid_count = sum(
                    "invalid app ID or Flathub URL" in issue
                    for issue in batch_issues
                )
                duplicate_count = len(batch_issues) - invalid_count
                batch_status = (
                    f"{len(batch_ids)} app(s) ready."
                    if batch_ids
                    else "Paste one or more app IDs or Flathub URLs."
                )

                if duplicate_count:
                    batch_status += f" {duplicate_count} duplicate(s) will be skipped."
                if invalid_count:
                    batch_status += f" {invalid_count} invalid line(s) need attention."
                if batch_issues:
                    batch_status += "\n" + "\n".join(batch_issues[:8])

                if flathub_exists:
                    install_enabled = bool(batch_ids) and invalid_count == 0
                    if not batch_issues:
                        batch_status = (
                            f"{len(batch_ids)} app(s) ready for {scope_name} installation."
                        )
                    add_enabled = False
                elif batch_ids:
                    batch_status += (
                        f"\nFlathub remote is not available in {scope_name} scope."
                    )
                    add_enabled = bool(batch_ids) and invalid_count == 0
                    install_enabled = False
                else:
                    add_enabled = False
                    install_enabled = False

                dialog.batch_status_label.set_label(batch_status)
                dialog.batch_status_label.set_visible(True)
                status = "Review the list above before installing."
            else:
                dialog.batch_status_label.set_label("")
                dialog.batch_status_label.set_visible(False)

                if flathub_exists:
                    status = f"Flathub remote is available in {scope_name} scope."
                    install_enabled = bool(app_id)
                    add_enabled = False
                else:
                    status = (
                        f"Flathub remote is not available in {scope_name} scope.\n"
                        "Click Add Flathub to add it."
                    )
                    install_enabled = False
                    add_enabled = True

                if extract_flathub_app_id(value):
                    status = (
                        f"Flathub app page detected: {app_id}.\n"
                        f"{status}"
                    )

            if hasattr(dialog, "delete_source_check"):
                dialog.delete_source_check.set_sensitive(False)
                dialog.delete_source_check.set_active(False)
        else:
            dialog.id_label.set_visible(True)
            dialog.id_entry.set_visible(True)
            paths = getattr(dialog, "flatpakref_paths", []) or []
            value = dialog.file_entry.get_text().strip()
            has_flatpakref = any(
                Path(path).suffix.lower() == ".flatpakref"
                for path in paths
            ) or (
                not paths
                and Path(value.split("?", 1)[0]).suffix.lower() == ".flatpakref"
            ) or (
                not paths and bool(extract_flathub_app_id(value))
            )
            dialog.user_check.set_visible(has_flatpakref)

            if paths:
                install_enabled = True
                add_enabled = False

                # classify_install_paths returns five buckets — the
                # offline .flatpak bundle included — so unpack all five:
                # a four-way unpack raised here on every path selection
                # (browse, drop, drop-on-window) and left the Install
                # button dead.
                (
                    deb_paths,
                    flatpakref_paths,
                    appimage_paths,
                    flatpak_bundle_paths,
                    unsupported,
                ) = self._classify_install_paths(paths)
                if unsupported:
                    install_enabled = False
                    status = (
                        "Only .deb, .flatpakref, .flatpak, or .AppImage "
                        "files can be installed here."
                    )
                else:
                    status = (
                        f"{len(deb_paths)} .deb and "
                        f"{len(flatpakref_paths)} .flatpakref and "
                        f"{len(flatpak_bundle_paths)} .flatpak and "
                        f"{len(appimage_paths)} .AppImage file(s) selected."
                    )
                    if appimage_paths:
                        status += (
                            "\nAppImages will be copied into your user applications "
                            "folder and launched without sandboxing."
                        )

                if hasattr(dialog, "delete_source_check"):
                    dialog.delete_source_check.set_sensitive(not unsupported)
            else:
                flathub_app_id = extract_flathub_app_id(value)

                if flathub_app_id:
                    try:
                        flathub_exists = flathub_remote_exists(user_install)
                    except Exception:
                        flathub_exists = False

                    scope_name = "user" if user_install else "system"
                    status = f"Flathub app page detected: {flathub_app_id}."
                    if flathub_exists:
                        status += f"\nFlathub remote is available in {scope_name} scope."
                        install_enabled = True
                    else:
                        status += (
                            f"\nFlathub remote is not available in {scope_name} scope.\n"
                            "Click Add Flathub to add it."
                        )
                        add_enabled = True
                else:
                    install_enabled = bool(value)
                    add_enabled = False
                    if value and not (
                        value.startswith("http://")
                        or value.startswith("https://")
                        or Path(value).suffix.lower()
                        in {".deb", ".flatpakref", ".appimage"}
                    ):
                        install_enabled = False
                        status = (
                            "Choose a .deb, .flatpakref, or .AppImage file, "
                            "or paste a Flatpak URL."
                        )
                    else:
                        status = "Choose or drop install files, or paste a Flatpak URL."

                if hasattr(dialog, "delete_source_check"):
                    is_url = (
                        value.startswith("http://")
                        or value.startswith("https://")
                    )
                    is_local_file = bool(value) and not is_url

                    dialog.delete_source_check.set_sensitive(is_local_file)

                    if not is_local_file or flathub_app_id:
                        dialog.delete_source_check.set_active(False)

        dialog.status_label.set_label(status)

        dialog.add_flatpak_button.set_visible(mode_id or add_enabled)
        dialog.add_flatpak_button.set_sensitive(add_enabled and not busy)
        dialog.install_button.set_sensitive(install_enabled and not busy)

    def on_flatpak_install_response(self, dialog, response):
        if response == Gtk.ResponseType.CANCEL:
            dialog.destroy()
            return

        if response == Gtk.ResponseType.APPLY:
            user_install = dialog.user_check.get_active()
            self.window.flatpak_install.start_add_flathub_remote(dialog, user_install)
            return

        if response == Gtk.ResponseType.OK:
            if not dialog.install_button.get_sensitive():
                return

            mode_id = dialog.mode_id_button.get_active()
            user_install = dialog.user_check.get_active()

            if mode_id:
                batch_buffer = dialog.batch_text_view.get_buffer()
                batch_start, batch_end = batch_buffer.get_bounds()
                batch_text = batch_buffer.get_text(batch_start, batch_end, True)
                batch_ids, batch_issues = parse_flatpak_app_inputs(batch_text)

                if dialog.batch_expander.get_expanded():
                    if batch_issues or not batch_ids:
                        return

                    dialog.destroy()
                    self.window.install_files.start_flatpak_app_id_batch_install(
                        batch_ids,
                        user_install,
                    )
                    return

                value = dialog.id_entry.get_text().strip()

                if not value:
                    return

                dialog.destroy()

                self.window.flatpak_install.start_flatpak_install(
                    "id",
                    value,
                    user_install,
                    False,
                )

                return

            paths = getattr(dialog, "flatpakref_paths", []) or []

            if paths:
                delete_source = (
                    hasattr(dialog, "delete_source_check")
                    and dialog.delete_source_check.get_active()
                )

                deb_paths, flatpakref_paths, appimage_paths, flatpak_bundle_paths, unsupported = self._classify_install_paths(paths)
                if unsupported:
                    dialog.status_label.set_label(
                        "Only .deb, .flatpakref, .flatpak, or .AppImage "
                        "files can be installed here."
                    )
                    return

                dialog.destroy()
                self.window.install_files._confirm_appimage_install(
                    deb_paths,
                    flatpakref_paths,
                    appimage_paths,
                    flatpak_bundle_paths,
                    user_install,
                    delete_source,
                )

                return

            value = dialog.file_entry.get_text().strip()

            if not value:
                return

            flathub_app_id = extract_flathub_app_id(value)
            is_url = value.startswith("http://") or value.startswith("https://")

            if not is_url and Path(value).suffix.lower() in {
                ".deb",
                ".flatpakref",
                ".flatpak",
                ".appimage",
            }:
                deb_paths, flatpakref_paths, appimage_paths, flatpak_bundle_paths, unsupported = (
                    self._classify_install_paths([value])
                )
                if unsupported:
                    return
                dialog.destroy()
                self.window.install_files._confirm_appimage_install(
                    deb_paths,
                    flatpakref_paths,
                    appimage_paths,
                    flatpak_bundle_paths,
                    user_install,
                    dialog.delete_source_check.get_active(),
                )
                return

            delete_source = (
                hasattr(dialog, "delete_source_check")
                and dialog.delete_source_check.get_active()
                and bool(value)
                and not is_url
            )

            dialog.destroy()

            self.window.flatpak_install.start_flatpak_install(
                "id" if flathub_app_id else "ref",
                value,
                user_install,
                delete_source,
            )

