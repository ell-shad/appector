"""The Settings dialog (roadmap phase 1).

An ``Adw.Dialog`` with the two auto-check toggles and the check interval.
Every change is written straight through :mod:`appector.settings`, so the
values are on disk before the dialog closes and the next scheduler run
(phase 2) reads them back.

Both toggles start **off** (roadmap §9.1): the dialog is where the user
opts in, either from the one-time first-run prompt or later from the main
menu. The rows are built from the current values *before* the change
handlers are connected, so constructing the dialog never fires a spurious
save.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from datetime import datetime

from gi.repository import Adw, Gtk

from .. import settings as settings_store
from .a11y import _set_accessible_label

# Label + hours for the interval combo. Daily and Weekly only (roadmap §3);
# the value, not the index, is what gets stored.
INTERVAL_CHOICES = (("Daily", 24), ("Weekly", 24 * 7))


class SettingsDialog(Adw.Dialog):
    """The "Settings…" dialog. ``on_change`` is called after each write."""

    def __init__(self, on_change):
        super().__init__()
        self._on_change = on_change
        self.set_title("Settings")
        # Adw.Dialog sizes itself to its content, which made the settings
        # window wrap every subtitle into a cramped column. Pin a readable
        # width like the other dialogs do.
        self.set_content_width(600)

        values = settings_store.current()

        page = Adw.PreferencesPage()

        updates = Adw.PreferencesGroup()
        updates.set_title("Update checks")
        updates.set_description(
            "Appector can look for updates in the background and show you "
            "what is available. Both checks are off until you turn them on."
        )

        self.app_updates_row = Adw.SwitchRow()
        self.app_updates_row.set_title("Check for installed app updates")
        self.app_updates_row.set_subtitle(
            "Silently checks APT, Snap and Flatpak for updates to installed apps."
        )
        self.app_updates_row.set_active(bool(values["auto_check_app_updates"]))

        self.self_updates_row = Adw.SwitchRow()
        self.self_updates_row.set_title("Check for Appector updates")
        self.self_updates_row.set_subtitle(
            "Looks for a newer Appector in your configured APT repository "
            "and offers it here."
        )
        self.self_updates_row.set_active(bool(values["auto_check_self_updates"]))

        self.interval_row = Adw.ComboRow()
        self.interval_row.set_title("Check interval")
        self.interval_row.set_subtitle("How often a background check may run.")
        self.interval_row.set_model(
            Gtk.StringList.new([label for label, _hours in INTERVAL_CHOICES])
        )
        hours = values["auto_check_interval_hours"]
        self.interval_row.set_selected(
            next(
                (
                    index
                    for index, (_label, choice) in enumerate(INTERVAL_CHOICES)
                    if choice == hours
                ),
                0,
            )
        )

        # Initial values are in place; only now connect, so populating the
        # dialog from the settings cannot write them back or notify.
        self.app_updates_row.connect("notify::active", self._on_app_updates_toggled)
        self.self_updates_row.connect("notify::active", self._on_self_updates_toggled)
        self.interval_row.connect("notify::selected", self._on_interval_changed)

        updates.add(self.app_updates_row)
        updates.add(self.self_updates_row)
        updates.add(self.interval_row)
        page.add(updates)

        # Informational: when the last inventory backup was written
        # (roadmap §6.2). Creating one lives in the main menu's Backup
        # section, so this row reports rather than triggers.
        backup = Adw.PreferencesGroup()
        backup.set_title("Backup")
        backup.set_description(
            "Create a portable snapshot of your app list, settings and "
            "marks from Create backup… in the main menu."
        )
        self.backup_row = Adw.ActionRow()
        self.backup_row.set_title("Last backup")
        self.backup_row.set_subtitle(
            self._last_backup_subtitle(values["last_backup"])
        )
        backup.add(self.backup_row)
        page.add(backup)

        # Adw.Dialog ships no chrome of its own: without a header bar the
        # dialog showed neither its title nor any way to close it except
        # the Escape key. Add both, the way Adw.PreferencesDialog does.
        # Adw.HeaderBar would inject its own back/close button next to
        # ours (show-back-button defaults to True), so turn that off —
        # one clear close button, not two.
        header = Adw.HeaderBar()
        header.set_show_back_button(False)
        title_widget = Gtk.Label(label="Settings")
        title_widget.add_css_class("title")
        header.set_title_widget(title_widget)
        close_button = Gtk.Button(icon_name="window-close-symbolic")
        close_button.set_tooltip_text("Close")
        _set_accessible_label(close_button, "Close")
        close_button.connect("clicked", lambda *_button: self.close())
        header.pack_end(close_button)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(page)
        self.set_child(toolbar)

    @staticmethod
    def _last_backup_subtitle(timestamp):
        if not timestamp:
            return "Never"
        try:
            when = datetime.fromtimestamp(timestamp).astimezone()
        except (OSError, OverflowError, ValueError):
            return "Unknown"
        return when.strftime("%Y-%m-%d %H:%M")

    def _on_app_updates_toggled(self, row, *_args):
        settings_store.update(auto_check_app_updates=row.get_active())
        self._on_change()

    def _on_self_updates_toggled(self, row, *_args):
        settings_store.update(auto_check_self_updates=row.get_active())
        self._on_change()

    def _on_interval_changed(self, row, *_args):
        index = row.get_selected()
        if 0 <= index < len(INTERVAL_CHOICES):
            settings_store.update(
                auto_check_interval_hours=INTERVAL_CHOICES[index][1]
            )
            self._on_change()
