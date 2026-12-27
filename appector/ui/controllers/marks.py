"""Mark persistence + marking + bulk marking (A-01 extraction).

The window used to spread this over three regions: the private
marked.json round-trip (load/save), the marking core (entries reader,
marked-UI refresh, mark/unmark items, the two button handlers, the
visible-items reader) and the bulk actions (mark/unmark visible,
clear all). It lives here now (R2 of the Phase 5 plan); the window
keeps the mark *state* (``marked_keys``, the counts), the pinned
button-handler delegates and the three context-menu bulk handlers
(``add_context_action`` resolves those by name off the window), and
reaches the controller only through ``self.window``.
"""

import json
import os
import stat

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk

from ...actions import app_key
from ...paths import write_private_json
from ...policy import can_remove, is_blocked
from ..sensitivity import sensitivity_state


class MarksController:
    """Owns staged-removal marks end to end."""

    def __init__(self, window):
        self.window = window


    def load_marked_keys(self):
        """Load staged removal marks from the private Appector state file.

        Marks are only a staging selection; removal always requires an
        explicit preview and confirmation, so restoring them is safe. Unknown
        or malformed keys are ignored.
        """
        path = self.window._state_dir() / "marked.json"
        descriptor = None
        try:
            flags = os.O_RDONLY
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(path, flags)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return set()
            with os.fdopen(descriptor, "r", encoding="utf-8") as source:
                descriptor = None
                data = json.load(source)
        except (OSError, ValueError):
            return set()
        finally:
            if descriptor is not None:
                os.close(descriptor)

        if not isinstance(data, dict):
            return set()

        keys = data.get("marked")
        if not isinstance(keys, list):
            return set()

        return {key for key in keys if isinstance(key, str) and key}

    def save_marked_keys(self):
        """Persist staged removal marks with user-only permissions."""
        try:
            write_private_json(
                self.window._state_dir() / "marked.json",
                {"marked": sorted(self.window.marked_keys)},
            )
        except (OSError, TypeError, ValueError):
            # Mark persistence is a convenience; never let it break the UI.
            pass

    # ------------------------------------------------------------
    # Marking
    # ------------------------------------------------------------

    def get_marked_entries(self):
        """Marked apps, one row per removal unit.

        APT/Flatpak/Snap rows share a key by design when one package
        carries several launchers (an office suite): marking any of them
        marks the package, so the batch must plan and run the removal
        once instead of three times.
        """
        entries = [
            app
            for app in self.window.current_apps
            if app_key(app) in self.window.marked_keys
        ]
        # Dedup by key for managers where a single package can have
        # several launchers. Manual/AppImage rows are kept distinct.
        seen = set()
        unique = []
        for app in entries:
            manager = str(getattr(app, "manager", ""))
            if manager in {"APT", "Flatpak", "Snap"}:
                key = app_key(app)
                if key in seen:
                    continue
                seen.add(key)
            unique.append(app)
        return unique

    def update_marked_ui(self):
        marked_entries = self.get_marked_entries()
        removable_marked = [app for app in marked_entries if can_remove(app)]
        self.window.removable_marked_count = len(removable_marked)
        marked_available = len(self.window.marked_keys) > 0
        state = sensitivity_state(
            marked_keys=len(self.window.marked_keys),
            removable_marked=self.window.removable_marked_count,
        )

        if hasattr(self.window, "remove_marked_summary"):
            count = self.window.removable_marked_count
            noun = "app" if count == 1 else "apps"
            self.window.remove_marked_summary.set_label(
                f"{count} removable {noun} marked"
            )

        if hasattr(self.window, "action_remove_marked"):
            # CONCUR-1: the table AND the gate — while a flow runs, no
            # removal may start, whatever the counts say.
            self.window.action_remove_marked.set_enabled(
                state.remove_marked and not self.window.coordinator.busy
            )

        if hasattr(self.window, "remove_marked_button"):
            self.window.remove_marked_button.set_tooltip_text(
                f"Preview removal of {self.window.removable_marked_count} marked app(s)"
            )
            self.window.remove_marked_button.set_sensitive(
                state.remove_marked and not self.window.coordinator.busy
            )

        if hasattr(self.window, "remove_action_revealer"):
            self.window.remove_action_revealer.set_reveal_child(
                state.remove_revealer
            )

        if hasattr(self.window, "marked_only_toggle"):
            self.window.marked_only_toggle.set_sensitive(state.marked_only)

            if not marked_available and self.window.marked_only:
                self.window.marked_only = False
                self.window.marked_only_toggle.set_active(False)
                self.window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)

        self.window.update_context_menu_state()

        if hasattr(self.window, "action_clear_all_marks"):
            self.window.action_clear_all_marks.set_enabled(state.clear_marks)

        if hasattr(self.window, "clear_all_marks_button"):
            self.window.clear_all_marks_button.set_sensitive(state.clear_marks)

    def mark_items(self, items):
        changed = False
        skipped_protected = 0

        for item in items:
            if is_blocked(item):
                skipped_protected += 1
                continue

            key = app_key(item)

            if key and key not in self.window.marked_keys:
                self.window.marked_keys.add(key)
                changed = True

        if changed:
            self.save_marked_keys()
            self.window._apply_mark_state(items)
        if skipped_protected:
            self.window.show_toast(
                f"Skipped {skipped_protected} protected package(s)"
            )

    def unmark_items(self, items):
        changed = False

        for item in items:
            key = app_key(item)

            if key and key in self.window.marked_keys:
                self.window.marked_keys.remove(key)
                changed = True

        if changed:
            self.save_marked_keys()
            self.window._apply_mark_state(items)

    def on_mark_clicked(self, button=None):
        items = self.window.get_selected_items()

        if not items:
            self.window.show_toast("No apps selected")
            return

        self.mark_items(items)

    def on_unmark_clicked(self, button=None):
        items = self.window.get_selected_items()

        if not items:
            self.window.show_toast("No apps selected")
            return

        self.unmark_items(items)

    # ------------------------------------------------------------
    # Bulk marking
    # ------------------------------------------------------------

    def get_visible_items(self):
        items = []

        try:
            n = self.window.list_store.get_n_items()
        except Exception:
            return items

        for position in range(n):
            try:
                item = self.window.list_store.get_item(position)
            except Exception:
                continue

            if item and self.window.filtering.filter_func(item):
                items.append(item)

        return items

    def mark_all_visible(self):
        if self.window.filtering._focus_is_editable():
            return
        visible_items = [
            item for item in self.get_visible_items()
            if can_remove(item)
        ]

        changed = False
        marked_count = 0

        for item in visible_items:
            key = app_key(item)

            if key and key not in self.window.marked_keys:
                self.window.marked_keys.add(key)
                changed = True
                marked_count += 1

        if changed:
            self.save_marked_keys()
            self.window._apply_mark_state(visible_items)
            noun = "app" if marked_count == 1 else "apps"
            self.window.show_toast(
                f"Marked {marked_count} visible removable {noun}"
            )
        else:
            self.window.show_toast("No unmarked removable apps are visible")

    def unmark_all_visible(self):
        """Clear the mark on every visible entry (G-05)."""
        if self.window.filtering._focus_is_editable():
            return

        visible_items = self.get_visible_items()
        visible_keys = {app_key(item) for item in visible_items}
        removed = visible_keys & self.window.marked_keys

        if not removed:
            self.window.show_toast("No marked apps are visible")
            return

        self.window.marked_keys.difference_update(removed)
        self.save_marked_keys()
        self.window._apply_mark_state(visible_items)
        noun = "app" if len(removed) == 1 else "apps"
        self.window.show_toast(f"Unmarked {len(removed)} visible {noun}")

    def clear_all_marks(self):
        if not self.window.marked_keys:
            self.window.show_toast("No marked apps to clear")
            return

        self.window.marked_keys.clear()
        self.save_marked_keys()
        self.window._apply_mark_state()
        self.window.show_toast("All marks cleared")

