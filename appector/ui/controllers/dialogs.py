"""Message-dialog builders (A-01 extraction).

The window used to keep two Adw alert builders: ``show_message`` (the
G-09 modal dozens of call sites use) and ``_show_confirm_dialog`` (the
destructive-consent dialog the maintenance and install flows wait
behind). They live here now (R2 of the Phase 5 plan); the window keeps
both names as one-line delegates because tests patch them on the
window instance and every caller goes through the window.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw


class DialogsController:
    """Builds the app's Adw alert dialogs."""

    def __init__(self, window):
        self.window = window

    def show_message(self, title, message, message_type=None):
        """Show a modal message (G-09: every message dialog is an Adw alert).

        ``message_type`` is still accepted so the many call sites that pass
        ``Gtk.MessageType.*`` keep working; ``Adw.AlertDialog`` carries no
        severity icon, so the argument is ignored — the heading and body
        say it all.
        """
        dialog = Adw.AlertDialog.new(title, message)
        dialog.add_response("close", "Close")
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.present(self.window)
        return dialog

    def _show_confirm_dialog(
        self,
        title,
        message,
        confirm_label,
        on_confirm_callback,
        *callback_args,
        on_decline=None,
    ):
        # G-09: the package requires libadwaita >= 1.5 and Adw.AlertDialog
        # is 1.5+, so the old Gtk.MessageDialog fallback is dead weight.
        dialog = Adw.AlertDialog.new(title, message)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("confirm", confirm_label)
        dialog.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(d, response):
            if response == "confirm":
                on_confirm_callback(*callback_args)
            elif on_decline is not None:
                # CONCUR-1: dismissing the consent ends the flow that
                # waited behind it (Escape and click-away are the
                # "cancel" response too).
                on_decline()

        dialog.connect("response", on_response)
        dialog.present(self.window)
