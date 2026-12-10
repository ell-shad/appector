"""Flatpak source installation + Add-Flathub remote (A-01 extraction).

The window used to spread this workflow over six methods in two
regions: adding the Flathub remote (with the gate held and the install
dialog kept responsive) and running a flatpak install from an id, URL
or file with its progress dialog and outcome reporting. It lives here
now (R2 of the Phase 5 plan) and reaches the window only through
``self.window`` for the shared services: the flow gate, dialogs,
dialog-state refresh, reload.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from pathlib import Path

from gi.repository import GLib, Gtk

from ...managers.flatpak import add_flathub_remote, install_flatpak_source
from ..progress_dialog import TaskProgressDialog
from ..tasks import run_async


class FlatpakInstallController:
    """The flatpak install + Flathub remote workflows, owned end to end."""

    def __init__(self, window):
        self.window = window


    # ------------------------------------------------------------
    # Add Flathub remote
    # ------------------------------------------------------------

    def start_add_flathub_remote(self, dialog, user_install):
        # CONCUR-1: adding a remote mutates the system, so it takes the
        # app-wide gate; the dialog stays as it is when the gate refuses.
        flow = self.window.begin_flow("add-flathub remote")
        if flow is None:
            return

        dialog._busy = True

        dialog.status_label.set_label("Adding Flathub remote…")

        dialog.add_flatpak_button.set_sensitive(False)
        dialog.install_button.set_sensitive(False)

        run_async(
            lambda: self.add_flathub_remote_worker(flow, dialog, user_install),
            on_error=lambda error: self.window._worker_failed(
                "Flathub remote setup", error
            ),
            name="add-flathub",
        )

    def add_flathub_remote_worker(self, flow, dialog, user_install):
        success, message = add_flathub_remote(user_install)

        GLib.idle_add(
            self.on_add_flathub_remote_finished,
            flow,
            dialog,
            success,
            message,
        )

    def on_add_flathub_remote_finished(self, flow, dialog, success, message):
        # The gate opens whatever happened to the dialog: a flow may only
        # end from its own finish path (CONCUR-1).
        self.window._finish_flow(flow, "ok" if success else "failed")
        self.window._release_flow(flow)

        try:
            if not dialog.get_visible():
                return False
        except Exception:
            return False

        dialog._busy = False

        self.window.install_dialog.update_flatpak_install_dialog_state(dialog)

        if not success:
            dialog.status_label.set_label(
                "Failed to add Flathub remote.\n\n"
                + self.window._shorten_text(message, 800)
            )

        return False

    # ------------------------------------------------------------
    # Flatpak installation execution
    # ------------------------------------------------------------

    def start_flatpak_install(self, source_type, value, user_install, delete_source=False):
        if source_type == "id":
            label = value
        elif value.startswith("http://") or value.startswith("https://"):
            label = value
        else:
            label = Path(value).name

        flow = self.window.begin_flow("Flatpak installation")
        if flow is None:
            return
        # Consent happened in the install dialog (the user pressed
        # Install there), so the machine walks through it at once.
        flow.ask_confirmation()
        flow.start_running()
        dialog = TaskProgressDialog(
            self.window, "Installing Flatpak"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(f"Installing {label}…")

        run_async(
            lambda: self.flatpak_install_worker(
                flow, dialog, source_type, value, user_install, delete_source
            ),
            on_error=lambda error: self.window._worker_failed(
                "Flatpak installation", error
            ),
            name="flatpak-install",
        )

    def flatpak_install_worker(
        self, flow, dialog, source_type, value, user_install, delete_source
    ):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        success, message = install_flatpak_source(
            source_type,
            value,
            user_install,
            output_callback=output_callback,
            delete_source=delete_source,
        )

        GLib.idle_add(
            self.on_flatpak_install_finished,
            flow,
            dialog,
            success,
            message,
        )

    def on_flatpak_install_finished(self, flow, dialog, success, message):
        self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:

            if success:
                self.window._close_flow_dialog(dialog, "ok", flow=flow)

                self.window.reload()

                self.window.show_message(
                    "Installation finished",
                    (
                        message
                        if "installation file" in message.lower()
                        else "Flatpak installation completed successfully."
                    ),
                    Gtk.MessageType.INFO,
                )
            else:
                dialog.finish_failure(message)
                # Kept open for review; the "closed" handler releases the
                # gate.
        else:
            self.window._release_flow(flow)

        return False
