"""Inventory backup: create (and, next, restore) an app-list snapshot.

Roadmap §6. Creation is deliberately light: it serializes rows that are
already on screen — no rescan (R1 §9.4) — into a file the *user* chooses,
then records when it happened. Nothing privileged runs, nothing outside the
chosen path is touched, and the write itself is atomic and private in
:mod:`appector.backup`.

Restore is the half that can change the system; it lives here too and walks
the flow gate like every other operation that proposes a change.
"""

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk

from ... import settings
from ...backup import (
    BackupError,
    backup_default_name,
    build_backup,
    write_backup,
)
from .dialogs import _chooser_was_dismissed
from ..tasks import run_async


class BackupController:
    """The main menu's Backup section (``win.create-backup``, …)."""

    def __init__(self, window):
        self.window = window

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
        payload = build_backup(apps, settings_values=values, marks=marks)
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
