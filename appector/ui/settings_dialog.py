"""The Settings dialog (roadmap phase 1).

An ``Adw.Dialog`` with the two auto-check toggles and the check interval.
Every change is written straight through :mod:`appector.settings`, so the
values are on disk before the dialog closes and the next scheduler run
(phase 2) reads them back.

Both toggles start **on** (roadmap 13.8): the dialog is where the user
opts *out*, either after the one-time first-run notice or later from the
main menu. The rows are built from the current values *before* the change
handlers are connected, so constructing the dialog never fires a spurious
save.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from datetime import datetime

from gi.repository import Adw, Gtk

from .. import settings as settings_store

# Label + hours for the interval combo. Daily and Weekly only (roadmap §3);
# the value, not the index, is what gets stored.
INTERVAL_CHOICES = (("Daily", 24), ("Weekly", 24 * 7))

# Minimum file age for the personal cleaners (roadmap §13.5). The value
# only ever tightens a rule: "Rule default" keeps each rule's own cutoff,
# and larger settings drop everything younger than they say.
CLEANUP_AGE_CHOICES = (
    ("Rule default", 0),
    ("1 day", 24),
    ("1 week", 24 * 7),
    ("1 month", 24 * 30),
)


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
            "Appector looks for updates in the background and shows you "
            "what is available. Both checks are on by default; turn them "
            "off here if you prefer to check manually."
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
        # submenu, so this row reports rather than triggers.
        backup = Adw.PreferencesGroup()
        backup.set_title("Backup")
        backup.set_description(
            "Create a portable snapshot of your app list, settings and "
            "marks from Create backup… in the main menu → Backup."
        )
        self.backup_row = Adw.ActionRow()
        self.backup_row.set_title("Last backup")
        self.backup_row.set_subtitle(
            self._last_backup_subtitle(values["last_backup"])
        )
        backup.add(self.backup_row)
        page.add(backup)

        # Personal cleaner preferences (roadmap §13.5): an age threshold
        # that can only tighten each rule's own cutoff, and a keep list
        # of absolute paths the user rules must preserve.
        cleanup = Adw.PreferencesGroup()
        cleanup.set_title("Cleanup")
        cleanup.set_description(
            "Applies to Trash, Temporary files and Thumbnail cache. Both "
            "settings can only protect more files, never fewer."
        )

        self.cleanup_age_row = Adw.ComboRow()
        self.cleanup_age_row.set_title("Minimum file age")
        self.cleanup_age_row.set_subtitle(
            "Ignore files that have not been untouched this long."
        )
        self.cleanup_age_row.set_model(
            Gtk.StringList.new(
                [label for label, _hours in CLEANUP_AGE_CHOICES]
            )
        )
        age_hours = values["cleanup_min_age_hours"]
        self.cleanup_age_row.set_selected(
            next(
                (
                    index
                    for index, (_label, choice) in enumerate(CLEANUP_AGE_CHOICES)
                    if choice == age_hours
                ),
                0,
            )
        )

        self.cleanup_keep_row = Adw.EntryRow()
        self.cleanup_keep_row.set_title(
            "Keep these paths (comma-separated, absolute)"
        )
        self.cleanup_keep_row.set_show_apply_button(True)
        self.cleanup_keep_row.set_text(
            ", ".join(values["cleanup_keep_paths"])
        )

        self.cleanup_age_row.connect(
            "notify::selected", self._on_cleanup_age_changed
        )
        self.cleanup_keep_row.connect("apply", self._on_cleanup_keep_applied)

        self.auto_clean_leftovers_row = Adw.SwitchRow()
        self.auto_clean_leftovers_row.set_title("Auto-remove leftovers on uninstall")
        self.auto_clean_leftovers_row.set_subtitle(
            "After a successful removal, offer to delete the app's "
            "leftover folders (Flatpak data, Snap data, APT config)."
        )
        self.auto_clean_leftovers_row.set_active(
            values["auto_clean_leftovers"]
        )
        self.auto_clean_leftovers_row.connect(
            "notify::active", self._on_auto_clean_leftovers_changed
        )

        cleanup.add(self.cleanup_age_row)
        cleanup.add(self.cleanup_keep_row)
        cleanup.add(self.auto_clean_leftovers_row)
        page.add(cleanup)

        # Adw.Dialog ships no chrome of its own: without a header bar the
        # dialog showed neither its title nor any way to close it except
        # the Escape key. Adw.HeaderBar shows the dialog title from the
        # Adw.Dialog, and libadwaita adds its own close control when the
        # dialog is presented (the floating sheet's sheet.close button,
        # or the window controls borderless-window fallback). Do not add
        # a close button here — that gave the dialog two of them.
        header = Adw.HeaderBar()
        header.set_show_back_button(False)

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

    def _on_cleanup_age_changed(self, row, *_args):
        index = row.get_selected()
        if 0 <= index < len(CLEANUP_AGE_CHOICES):
            settings_store.update(
                cleanup_min_age_hours=CLEANUP_AGE_CHOICES[index][1]
            )
            self._on_change()

    def _on_auto_clean_leftovers_changed(self, row, *_args):
        settings_store.update(auto_clean_leftovers=row.get_active())
        self._on_change()

    def _on_cleanup_keep_applied(self, row, *_args):
        """Store the keep list when the user presses Enter/Apply.

        Entries that are not absolute paths are dropped rather than
        stored: the validator would reject them anyway, and silently
        ignoring ``relative/paths`` beats a settings file that refuses
        to load. The row is rewritten with what was actually kept so
        the text on screen never lies about the stored value.
        """
        paths = []
        for chunk in row.get_text().split(","):
            path = chunk.strip()
            if path.startswith("/") and path not in paths:
                paths.append(path)
        row.set_text(", ".join(paths))
        settings_store.update(cleanup_keep_paths=paths)
        self._on_change()
