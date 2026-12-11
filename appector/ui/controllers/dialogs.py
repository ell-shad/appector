"""Message-dialog + chooser builders (A-01 extraction).

The window used to keep the Adw alert builders (``show_message`` — the
G-09 modal dozens of call sites use — and ``_show_confirm_dialog`` —
the destructive-consent dialog the maintenance and install flows wait
behind) plus the remaining builders: the about dialog, the shortcuts
window (built from the shared tables in ``appector.ui.shortcuts``) and
the export file chooser. They live here now (R2 of the Phase 5 plan);
the window keeps the pinned names as one-line delegates and reaches
the controller only through ``self.window``.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from ... import __version__
from ..shortcuts import (
    SHORTCUT_ACCELERATORS,
    SHORTCUT_GROUPS,
    _SCOPE_ACTIONS,
)


class DialogsController:
    """Builds the app's Adw/Gtk dialogs."""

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

    def _show_export_app_list_dialog(self, file_format):
        initial_name = f"installed-apps.{file_format}"
        if hasattr(Gtk, "FileDialog"):
            file_dialog = Gtk.FileDialog.new()
            file_dialog.set_title(
                f"Export installed app list as {file_format.upper()}"
            )
            file_dialog.set_initial_name(initial_name)

            def on_saved(dialog, result):
                try:
                    file = dialog.save_finish(result)
                    path = file.get_path() if file else None
                    if path:
                        self.window._export_installed_apps(path, file_format)
                except GLib.Error as error:
                    # U6: DISMISSED/CANCELLED is the user closing the
                    # chooser — not a failure to report.
                    if error.domain == "gtk-dialog-error-quark" and error.code in (
                        0,  # Gtk.DialogError.DISMISSED
                        1,  # Gtk.DialogError.CANCELLED
                    ):
                        return
                    self.window.show_message("Export failed", str(error),
                                      Gtk.MessageType.ERROR)
                except Exception as error:
                    self.window.show_message(
                        "Export failed",
                        str(error),
                        Gtk.MessageType.ERROR,
                    )

            file_dialog.save(self.window, None, on_saved)
            return

        chooser = Gtk.FileChooserNative.new(
            f"Export installed app list as {file_format.upper()}",
            self.window,
            Gtk.FileChooserAction.SAVE,
            "Export",
            "Cancel",
        )
        chooser.set_current_name(initial_name)
        chooser.connect(
            "response",
            self.on_export_app_list_chooser_response,
            file_format,
        )
        chooser.show()

    def on_export_app_list_chooser_response(self, chooser, response, file_format):
        if response == Gtk.ResponseType.ACCEPT:
            file = chooser.get_file()
            path = file.get_path() if file else None
            if path:
                self.window._export_installed_apps(path, file_format)
        chooser.destroy()

    def show_about_dialog(self):
        if hasattr(Adw, "AboutWindow"):
            about = Adw.AboutWindow(
                transient_for=self.window,
                application_name="Appector",
                version=__version__,
                developer_name="Elshad Guliyev",
                copyright="© 2026 Elshad Guliyev",
                application_icon="com.appector.appector",
                website="https://github.com/ell-shad/appector",
            )
            about.set_license_type(Gtk.License.GPL_3_0)
            about.present()
        else:
            about = Gtk.AboutDialog(
                transient_for=self.window,
                modal=True,
            )
            about.set_program_name("Appector")
            about.set_version(__version__)
            about.set_comments("Unified installed app inventory")
            about.set_website("https://github.com/ell-shad/appector")
            about.set_logo_icon_name("com.appector.appector")
            about.set_license_type(Gtk.License.GPL_3_0)
            about.present()

    def show_shortcuts_window(self):
        """Build the shortcuts window from the shared shortcut table.

        Generating this from SHORTCUT_GROUPS keeps the help in step with the
        accelerators actually registered with the application.
        """
        accels = dict(SHORTCUT_ACCELERATORS)
        for _scope, (action_name, accelerator) in _SCOPE_ACTIONS.items():
            accels[f"win.{action_name}"] = [accelerator]

        def escape(text):
            return (
                text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )

        groups = []
        for group_title, entries in SHORTCUT_GROUPS:
            children = []
            for label, action_name in entries:
                accelerator = " ".join(accels.get(action_name, []))
                children.append(
                    "      <child>\n"
                    '        <object class="GtkShortcutsShortcut">\n'
                    f'          <property name="title">{escape(label)}</property>\n'
                    f'          <property name="accelerator">'
                    f"{escape(accelerator)}</property>\n"
                    "        </object>\n"
                    "      </child>\n"
                )
            groups.append(
                "    <child>\n"
                '      <object class="GtkShortcutsGroup">\n'
                f'        <property name="title">{escape(group_title)}</property>\n'
                + "".join(children)
                + "      </object>\n"
                "    </child>\n"
            )

        ui = (
            "<interface>\n"
            '  <object class="GtkShortcutsWindow" id="shortcuts">\n'
            '    <property name="modal">1</property>\n'
            "    <child>\n"
            '      <object class="GtkShortcutsSection">\n'
            '        <property name="section-name">shortcuts</property>\n'
            + "".join(groups)
            + "      </object>\n"
            "    </child>\n"
            "  </object>\n"
            "</interface>\n"
        )

        builder = Gtk.Builder.new_from_string(ui, -1)
        win = builder.get_object("shortcuts")

        if win:
            win.set_transient_for(self.window)
            win.present()

