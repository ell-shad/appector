"""Inventory backup: create and restore an app-list snapshot (roadmap §6).

Creation is deliberately light: it serializes rows that are already on
screen — no rescan (R1 §9.4) — into a file the *user* chooses, then
records when it happened. Nothing privileged runs, nothing outside the
chosen path is touched, and the write itself is atomic and private in
:mod:`appector.backup`.

Restore is the half that can change the system. It walks the same
pipeline every mutation uses — preview (the review dialog), plan
(:func:`appector.restore.plan_restore`), confirm (the Apply button is the
consent step), helper (the three plan-bound install actions) — and it
writes settings and marks only after execution actually began. Every
phase holds the flow gate like the update installation does.
"""

import time

import gi
import shutil
from pathlib import Path

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import GLib, Gtk

from ... import helper_client, settings
from ..._proc import _log_action
from ...actions import install_appimage_batch, install_flatpak_app_id_batch
from ...backup import (
    BackupError,
    backup_default_name,
    build_backup,
    classify_against_live,
    host_warnings,
    load_backup,
    write_backup,
)
from ...helper_client import HelperUnavailable
from ...restore import plan_restore
from ...scanners import scan_all
from ...settings import RESTOREABLE
from ..progress_dialog import TaskProgressDialog
from ..tasks import CancelToken, run_async
from .dialogs import _chooser_was_dismissed


class BackupController:
    """The main menu's Backup section (``win.create-backup``, …)."""

    def __init__(self, window):
        self.window = window
        self._restore_cancel = None

    # -- create (roadmap §6.2) ------------------------------------------

    def on_create_backup_clicked(self, *_args):
        """Ask where to save, then build and write the manifest."""
        initial_name = backup_default_name()
        if hasattr(Gtk, "FileDialog"):
            file_dialog = Gtk.FileDialog.new()
            file_dialog.set_title("Create an inventory backup")
            file_dialog.set_initial_name(initial_name)

            def on_saved(dialog, result):
                try:
                    file = dialog.save_finish(result)
                    path = file.get_path() if file else None
                    if path:
                        self.create_backup(path)
                except Exception as error:
                    # Closing the chooser without saving is not a failure.
                    if _chooser_was_dismissed(error):
                        return
                    self.window.show_message(
                        "Backup failed",
                        str(error),
                        Gtk.MessageType.ERROR,
                    )

            file_dialog.save(self.window, None, on_saved)
            return

        chooser = Gtk.FileChooserNative.new(
            "Create an inventory backup",
            self.window,
            Gtk.FileChooserAction.SAVE,
            "Save",
            "Cancel",
        )
        chooser.set_current_name(initial_name)
        chooser.connect(
            "response",
            lambda native, response: self._on_chooser_response(native, response),
        )
        chooser.show()

    def _on_chooser_response(self, chooser, response):
        if response != Gtk.ResponseType.ACCEPT:
            chooser.destroy()
            return
        path = chooser.get_file()
        target = path.get_path() if path else None
        chooser.destroy()
        if target:
            self.create_backup(target)

    def create_backup(self, path):
        """Snapshot the current rows and write them off the main loop.

        The rows, marks and settings are read *now*, on the main loop:
        the worker must never touch UI state the main loop owns.
        """
        apps = list(self.window.current_apps)
        marks = set(getattr(self.window, "marked_keys", None) or ())
        values = dict(settings.current())
        run_async(
            lambda: self._create_worker(path, apps, marks, values),
            on_done=lambda count: self._create_done(path, count),
            on_error=self._create_failed,
            name="create-backup",
        )

    @staticmethod
    def _create_worker(path, apps, marks, values):
        # Collect app data directories for Flatpak/Snap installs (Layer 2).
        app_data = []
        for app in apps:
            manager = str(getattr(app, "manager", "") or "")
            package_id = str(getattr(app, "package_id", "") or "")
            if manager == "Flatpak":
                app_data.append(
                    {
                        "name": str(getattr(app, "name", "") or package_id),
                        "manager": "Flatpak",
                        "scope": str(getattr(app, "installation", "") or "user"),
                        "package_id": package_id,
                        "path": f"/home/{__import__('os').getenv('USER', 'user')}/.var/app/{package_id}",
                        "size": 0,  # filled in below
                        "exclude_caches": True,
                        "source": "Flatpak user data",
                    }
                )
            elif manager == "Snap":
                app_data.append(
                    {
                        "name": str(getattr(app, "name", "") or package_id),
                        "manager": "Snap",
                        "scope": None,
                        "package_id": package_id,
                        "path": f"/home/{__import__('os').getenv('USER', 'user')}/snap/{package_id}/current",
                        "size": 0,
                        "exclude_caches": True,
                        "source": "Snap user data",
                    }
                )
        payload = build_backup(
            apps,
            settings_values=values,
            marks=marks,
            app_data=app_data,
        )
        write_backup(path, payload)
        return len(payload["apps"])

    def _create_done(self, path, count):
        settings.update(last_backup=time.time())
        self.window.show_toast(
            f"Backup saved — {count} app(s) written to {path}"
        )
        return False

    def _create_failed(self, error):
        message = (
            str(error)
            if isinstance(error, BackupError)
            else f"Could not create the backup:\n{error}"
        )
        self.window.show_message("Backup failed", message, Gtk.MessageType.ERROR)
        return False

    # -- restore: choose the file (roadmap §6.3 step 1) ------------------

    def on_restore_backup_clicked(self, *_args):
        """Ask which backup to restore, then load and classify it."""
        if hasattr(Gtk, "FileDialog"):
            file_dialog = Gtk.FileDialog.new()
            file_dialog.set_title("Restore from a backup")

            def on_open(dialog, result):
                try:
                    file = dialog.open_finish(result)
                    path = file.get_path() if file else None
                    if path:
                        self.start_restore_open(path)
                except Exception as error:
                    if _chooser_was_dismissed(error):
                        return
                    self.window.show_message(
                        "Restore failed",
                        str(error),
                        Gtk.MessageType.ERROR,
                    )

            file_dialog.open(self.window, None, on_open)
            return

        chooser = Gtk.FileChooserNative.new(
            "Restore from a backup",
            self.window,
            Gtk.FileChooserAction.OPEN,
            "Restore",
            "Cancel",
        )
        chooser.connect(
            "response",
            lambda native, response: self._on_open_response(native, response),
        )
        chooser.show()

    def _on_open_response(self, chooser, response):
        if response != Gtk.ResponseType.ACCEPT:
            chooser.destroy()
            return
        file = chooser.get_file()
        target = file.get_path() if file else None
        chooser.destroy()
        if target:
            self.start_restore_open(target)

    def start_restore_open(self, path):
        """Load the backup and live-scan in a gated worker (steps 1-2)."""
        flow = self.window.begin_flow("restore")
        if flow is None:
            return
        dialog = TaskProgressDialog(self.window, "Loading backup")
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status("Reading the backup and scanning installed apps…")
        run_async(
            lambda: self._restore_load_worker(flow, dialog, path),
            on_error=lambda error: self.window._worker_failed("restore", error),
            name="restore-load",
        )

    def _restore_load_worker(self, flow, dialog, path):
        try:
            backup_data = load_backup(path)
        except BackupError as error:
            # Expected, user-facing: report it as such, not as a crash.
            GLib.idle_add(self._restore_load_failed, flow, dialog, str(error))
            return
        scan = scan_all()
        buckets = classify_against_live(
            backup_data["apps"],
            scan.apps,
            scan.source_status,
            launchers=backup_data["appimage_launchers"],
        )
        warnings = host_warnings(backup_data)
        GLib.idle_add(
            self._restore_loaded, flow, dialog, path, backup_data, buckets, warnings
        )

    def _restore_load_failed(self, flow, dialog, message):
        self.window._finish_flow(flow, "failed")
        self.window._close_flow_dialog(
            dialog, "failed", message=message, flow=flow
        )
        self.window._release_flow(flow)
        self.window.show_message(
            "Cannot restore this backup", message, Gtk.MessageType.ERROR
        )
        return False

    def _restore_loaded(self, flow, dialog, path, backup_data, buckets, warnings):
        self.window._finish_flow(flow, "ok")
        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.window._release_flow(flow)
        if not backup_data["apps"]:
            self.window.show_message(
                "Nothing to restore",
                "This backup contains no applications.",
                Gtk.MessageType.INFO,
            )
            return False
        self._show_restore_review(path, backup_data, buckets, warnings)
        return False

    # -- restore: the review dialog (preview, roadmap §6.3 step 2) --------

    def _show_restore_review(self, path, backup_data, buckets, warnings):
        dialog = Gtk.Dialog(
            transient_for=self.window,
            modal=True,
            title="Restore from backup",
            default_width=700,
            default_height=620,
        )
        dialog.set_resizable(True)

        content = dialog.get_content_area()
        content.set_spacing(12)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(12)
        content.set_margin_end(12)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_min_content_width(540)
        scrolled.set_min_content_height(440)
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        results_box.set_margin_top(8)
        results_box.set_margin_bottom(8)
        results_box.set_margin_start(8)
        results_box.set_margin_end(8)
        scrolled.set_child(results_box)
        content.append(scrolled)

        def add_label(text, css=None, selectable=False):
            label = Gtk.Label(label=text)
            label.set_xalign(0)
            label.set_wrap(True)
            label.set_selectable(selectable)
            if css:
                label.add_css_class(css)
            results_box.append(label)
            return label

        def add_heading(text):
            label = Gtk.Label(label=text)
            label.set_xalign(0)
            label.add_css_class("heading")
            results_box.append(label)
            return label

        created = str(backup_data.get("created_at") or "unknown date")
        add_label(
            f"Backup from {created} · "
            f"{len(backup_data['apps'])} application(s) recorded",
            css="dim-label",
        )
        for warning in warnings:
            add_label(warning)

        # Group 1: already present — shown for context, never selected.
        installed = buckets["installed"]
        add_heading(f"Already installed · {len(installed)}")
        if not installed:
            add_label("None.", css="dim-label")
        for entry in installed:
            add_label(f"✓  {entry['name']}  ({entry['package_id']})", css="dim-label")

        # Group 2: missing — the restore selection, one checkbox per app.
        missing = buckets["missing"]
        add_heading(f"Missing · {len(missing)} will be restored")
        if not missing:
            add_label("None — everything in the backup is already present.",
                      css="dim-label")
        selections = []
        by_manager = {}
        for entry in missing:
            by_manager.setdefault(entry["manager"], []).append(entry)
        for manager in sorted(by_manager):
            entries = by_manager[manager]
            add_label(
                f"{manager} · {len(entries)} app{'s' if len(entries) != 1 else ''}",
                css="dim-label",
            )
            for entry in entries:
                row = Gtk.CheckButton()
                row.set_active(True)
                detail = entry["name"]
                if entry.get("version"):
                    detail += f"   {entry['version']}"
                label = Gtk.Label(label=detail)
                label.set_xalign(0)
                label.set_wrap(True)
                label.set_selectable(True)
                row.set_child(label)
                row.set_hexpand(True)
                results_box.append(row)
                selections.append((row, entry))

        # Group 3: cannot be restored here — explained, never selectable.
        unavailable = buckets["unavailable"]
        add_heading(f"Unavailable · {len(unavailable)}")
        if not unavailable:
            add_label("None.", css="dim-label")
        for entry in unavailable:
            add_label(
                f"○  {entry['name']} — {entry['reason']}", css="dim-label"
            )

        # App data note (roadmap Phase 6, item 6.4c): show AppData info
        # from the backup so users know what app data will be restored.
        app_data = backup_data.get("app_data", [])
        if app_data:
            add_heading(f"App data to restore · {len(app_data)}")
            for ad in app_data:
                label_text = f"• {ad.get('name', ad.get('package_id', '?'))}"
                if ad.get("size"):
                    label_text += f" ({ad['size']} bytes)"
                if ad.get("exclude_caches"):
                    label_text += " (caches excluded)"
                add_label(label_text, css="dim-label")

        if backup_data.get("settings") or backup_data.get("marks"):
            add_label(
                "Restoring also applies the backup's settings and replaces "
                "the staged removal marks.",
                css="dim-label",
            )
        add_label(f"The original backup stays at: {path}", css="dim-label")

        restore_button = dialog.add_button(
            "Restore selected", Gtk.ResponseType.APPLY
        )
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_widget(restore_button)

        def update_selection_state(*_args):
            count = sum(button.get_active() for button, _entry in selections)
            restore_button.set_label(f"Restore selected ({count})")
            restore_button.set_sensitive(count > 0)

        for check_button, _entry in selections:
            check_button.connect("toggled", update_selection_state)
        update_selection_state()

        def on_response(current_dialog, response):
            if response == Gtk.ResponseType.APPLY:
                selected = [
                    entry
                    for check_button, entry in selections
                    if check_button.get_active()
                ]
                current_dialog.destroy()
                if selected:
                    self.start_restore(selected, backup_data, path)
            else:
                current_dialog.destroy()

        dialog.connect("response", on_response)
        dialog.present()
        return False

    # -- restore: plan + execute (confirm → helper, roadmap §6.3 step 3) --

    def start_restore(self, selected, backup_data, path):
        """The review dialog was the consent step: plan, then execute."""
        flow = self.window.begin_flow("restore")
        if flow is None:
            return
        flow.ask_confirmation()
        flow.start_running()
        self._restore_cancel = CancelToken()
        dialog = TaskProgressDialog(
            self.window,
            "Restoring from backup",
            cancel_token=self._restore_cancel,
            flow=flow,
        )
        self.window.coordinator.attach_dialog(dialog)
        # The summary stays on screen for review: the gate releases when
        # the user closes the dialog.
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(f"Preparing to restore {len(selected)} app(s)…")
        run_async(
            lambda: self._restore_worker(
                flow,
                dialog,
                selected,
                backup_data,
                path,
                backup_data.get("app_data") or (),
            ),
            on_error=lambda error: self.window._worker_failed("restore", error),
            name="restore",
        )

    def _restore_worker(self, flow, dialog, selected, backup_data, path, app_data=None):
        cancel = self._restore_cancel.event

        def output_callback(line):
            if dialog:
                GLib.idle_add(dialog.append_output, line)

        # Step 3: build the plans (unprivileged simulations only). Any
        # planning error aborts the whole restore — consent was given for
        # a plan, and no plan means nothing may run.
        groups, warnings, errors = plan_restore(
            selected,
            launchers=backup_data.get("appimage_launchers") or (),
            app_data=app_data or (),
        )
        if errors:
            GLib.idle_add(
                self._restore_finished,
                flow,
                dialog,
                False,
                "\n".join(errors),
                warnings,
                [],
                [],
                backup_data,
                path,
                False,
                False,
            )
            return

        results = []
        failures = []
        for group in groups:
            manager = group["manager"]
            scope = group.get("scope")
            title = f"{manager} ({scope})" if scope else manager
            if cancel.is_set():
                failures.append(f"{title}: cancelled before this group ran.")
                continue
            package_ids = group["package_ids"]
            paths = group.get("paths") or []
            describing = ", ".join(package_ids) if package_ids else (
                f"{len(paths)} file(s)"
            )
            output_callback(f"Restoring {title}: {describing}")

            success = False
            message = ""
            result = None
            try:
                if manager == "APT":
                    result = helper_client.apt_install(
                        package_ids,
                        plan=group["plan"],
                        output_callback=output_callback,
                        cancel=cancel,
                    )
                    success, message = result.ok, result.message
                elif manager == "Snap":
                    result = helper_client.snap_install(
                        package_ids,
                        plan=group["plan"],
                        output_callback=output_callback,
                        cancel=cancel,
                    )
                    success, message = result.ok, result.message
                elif manager == "Flatpak" and scope == "system":
                    result = helper_client.install_flatpak_system(
                        package_ids,
                        plan=group["plan"],
                        output_callback=output_callback,
                        cancel=cancel,
                    )
                    success, message = result.ok, result.message
                elif manager == "Flatpak":
                    # User scope stays unprivileged, as everywhere else.
                    success, message, _count = install_flatpak_app_id_batch(
                        package_ids,
                        user_install=True,
                        output_callback=output_callback,
                    )
                elif manager == "AppImage":
                    success, message, _count = install_appimage_batch(
                        paths, output_callback=output_callback
                    )
                elif manager == "AppData":
                    # User application data: copy directories unprivileged.
                    extra_paths = group.get("extra_paths") or []
                    all_paths = list(paths) + list(extra_paths)
                    copied = 0
                    failed = []
                    for src in all_paths:
                        try:
                            src_path = Path(src)
                            if src_path.is_dir():
                                dest = Path.home() / src_path.name
                                if dest.exists():
                                    shutil.rmtree(dest)
                                shutil.copytree(src_path, dest)
                                copied += 1
                            else:
                                failed.append(f"{src}: not a directory")
                        except OSError as error:
                            failed.append(f"{src}: {error}")
                    success = not failed
                    message = f"Copied {copied} of {len(all_paths)} directory(ies)."
                    if failed:
                        message += " " + "; ".join(failed[:3])
            except (HelperUnavailable, OSError) as error:
                failures.append(f"{title}: {error}")
                continue

            if result is not None and result.cancelled:
                failures.append(f"{title}: Cancelled.")
                continue
            if success:
                results.append(f"{title}: {message or 'done.'}")
            else:
                failures.append(f"{title}: {message or 'failed.'}")

        cancelled = bool(self._restore_cancel and self._restore_cancel.cancelled)
        summary_parts = []
        if results:
            summary_parts.append(
                "Restored:\n" + "\n".join(f"• {line}" for line in results)
            )
        if failures:
            summary_parts.append(
                "Not restored:\n" + "\n".join(f"• {line}" for line in failures)
            )
        if warnings:
            summary_parts.append(
                "Notes:\n" + "\n".join(f"• {note}" for note in warnings)
            )
        summary = "\n\n".join(summary_parts) or "Nothing to restore."
        GLib.idle_add(
            self._restore_finished,
            flow,
            dialog,
            not failures,
            summary,
            warnings,
            results,
            failures,
            backup_data,
            path,
            True,
            cancelled,
        )

    def _restore_finished(
        self,
        flow,
        dialog,
        success,
        message,
        warnings,
        results,
        failures,
        backup_data,
        path,
        planned,
        cancelled,
    ):
        # Step 4: settings and marks are plain unprivileged writes; they
        # only happen once execution actually began (a planning refusal
        # leaves this machine untouched).
        if planned:
            self._apply_restore_state(backup_data)
        _log_action(
            f"RESTORE backup={path} restored={len(results)} "
            f"failed={len(failures)} state_applied={planned}"
        )

        if cancelled:
            self.window._finish_flow(flow, "cancelled")
        else:
            self.window._finish_flow(flow, "ok" if success else "failed")

        lines = [message]
        if planned:
            lines.append("Settings and staged marks from the backup were applied.")
        lines.append(f"The original backup was kept at: {path}")
        full_message = "\n\n".join(lines)

        if dialog:
            if cancelled:
                dialog.finish_cancelled(full_message)
            elif success:
                dialog.finish_results(full_message)
            else:
                dialog.finish_failure(full_message)
            # Kept open for review; the "closed" handler releases the gate.
        else:
            self.window._release_flow(flow)
        if planned:
            self.window.reload()
        return False

    def _apply_restore_state(self, backup_data):
        """Step 4: settings subset + marks, both plain 0600 writes."""
        values = backup_data.get("settings") or {}
        known = {key: values[key] for key in RESTOREABLE if key in values}
        if known:
            settings.update(**known)
        marks = backup_data.get("marks") or []
        if marks:
            self.window.marked_keys = set(
                mark for mark in marks if isinstance(mark, str) and mark
            )
            self.window.marks.save_marked_keys()
            if hasattr(self.window.marks, "update_marked_ui"):
                self.window.marks.update_marked_ui()
