"""Shortcut labels never drift from the surfaces they open (§14 N-4).

The shortcuts window is generated from ``SHORTCUT_GROUPS``, but the
menu and the Clean up… chooser own their own labels — three places a
wording can silently diverge. The historical case: the shortcuts table
said "Residual configurations" while the collapsed menu entry still
said "Cleanup and residuals", so the help promised something the menu
no longer contained.

The fix is a pinned table: every shared action appears here with the
exact label each surface shows, and both real surfaces are walked and
compared against it. Renaming a label anywhere — menu, shortcuts
window, or this table — fails the test until all three agree.

Needs ``gi`` and a display, so it skips headless like the other GUI
tests.
"""

import os
import tempfile
import unittest
import uuid
from unittest.mock import Mock, patch

from appector.ui.shortcuts import SHORTCUT_ACCELERATORS, SHORTCUT_GROUPS

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, Gtk

    from appector.window import MainWindow

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


# (action name, label in the main menu, label in the shortcuts window).
# A None shortcut label means the action has no shortcuts entry (the
# menu only owns it); a None menu label means the reverse.
MENU_VOCABULARY = (
    ("win.install", "Install apps…", "Install apps"),
    ("win.check-updates", "Installed app updates…",
     "Check for installed app updates"),
    ("win.export-app-list", "Export as CSV…",
     "Export installed app list as CSV"),
    ("win.export-app-list-json", "Export as JSON…",
     "Export installed app list as JSON"),
    ("win.show-log", "Activity Log", "Activity Log"),
    ("win.shortcuts", "Keyboard Shortcuts", "Keyboard shortcuts"),
    ("win.storage-health", "Storage health…", "Storage health"),
    ("win.settings", "Settings…", None),
    ("win.about", "About Appector", None),
    ("app.quit", "Quit", None),
    # The Clean up… chooser (Tools menu) and the residuals row inside it:
    # one vocabulary from menu to shortcuts window.
    ("win.clean-package-cache", "Clean up…", "Clean up"),
    # The residuals shortcut opens the Clean up… chooser row (the old
    # "Cleanup and residuals" menu entry is gone; the row label is the
    # vocabulary now).
    ("win.cleanup-residuals", None, "Residual configurations"),
)


class ShortcutBindingPins(unittest.TestCase):
    """The keybindings themselves, not only their labels (N-4)."""

    def test_the_clean_up_chooser_opens_with_ctrl_shift_c(self):
        accels = dict(SHORTCUT_ACCELERATORS)
        self.assertEqual(
            accels.get("win.clean-package-cache"),
            ["<Ctrl><Shift>c"],
        )

    def test_storage_health_opens_with_ctrl_shift_s(self):
        # The header-bar button and the menu entry share this binding;
        # the help window renders it from the same table.
        accels = dict(SHORTCUT_ACCELERATORS)
        self.assertEqual(
            accels.get("win.storage-health"),
            ["<Ctrl><Shift>s"],
        )

    def test_the_clean_up_binding_does_not_collide(self):
        seen = {}
        for action, accelerators in SHORTCUT_ACCELERATORS:
            for accelerator in accelerators:
                with self.subTest(accelerator=accelerator):
                    self.assertNotIn(
                        accelerator, seen,
                        f"{accelerator} is bound to both {seen.get(accelerator)} "
                        f"and {action}",
                    )
                    seen[accelerator] = action


def _application():
    """An unregistered Adw.Application: enough to parent a real window."""
    return Adw.Application(
        application_id=f"com.appector.appector.test.t{uuid.uuid4().hex}"
    )


def _menu_entries(menu):
    """Yield ``(action, label)`` for every item, through sections."""
    for index in range(menu.get_n_items()):
        action = menu.get_item_attribute_value(index, "action", None)
        label = menu.get_item_attribute_value(index, "label", None)
        if action is not None and label is not None:
            yield action.get_string(), label.get_string()
        for link_name in ("section", "submenu"):
            link = menu.get_item_link(index, link_name)
            if link is not None:
                yield from _menu_entries(link)


def _shortcut_labels():
    """Flatten SHORTCUT_GROUPS into ``{action: label}``."""
    labels = {}
    for _group_title, entries in SHORTCUT_GROUPS:
        for label, action in entries:
            labels[action] = label
    return labels


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class ShortcutLabelTests(unittest.TestCase):
    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        patcher = patch.dict(
            os.environ, {"XDG_STATE_HOME": state_home.name}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = _application()
        # The startup scan never finishes; this test only reads labels.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self.window.destroy)

    def test_every_menu_label_matches_the_pinned_vocabulary(self):
        menu = self.window.primary_menu_btn.get_menu_model()
        live = dict(_menu_entries(menu))

        for action, menu_label, _shortcut_label in MENU_VOCABULARY:
            if menu_label is None:
                continue
            with self.subTest(action=action):
                self.assertEqual(
                    live.get(action),
                    menu_label,
                    f"the menu's label for {action} drifted from "
                    "MENU_VOCABULARY",
                )

    def test_every_shortcut_label_matches_the_pinned_vocabulary(self):
        live = _shortcut_labels()

        for action, _menu_label, shortcut_label in MENU_VOCABULARY:
            if shortcut_label is None:
                continue
            with self.subTest(action=action):
                self.assertEqual(
                    live.get(action),
                    shortcut_label,
                    f"the shortcuts window's label for {action} drifted "
                    "from MENU_VOCABULARY",
                )

    def test_the_table_covers_every_menu_entry_it_claims(self):
        # Reverse direction: a stale table entry (action renamed or
        # removed) must fail too, not silently skip via .get().
        menu = self.window.primary_menu_btn.get_menu_model()
        live = dict(_menu_entries(menu))

        for action, menu_label, _shortcut_label in MENU_VOCABULARY:
            if menu_label is None:
                continue
            with self.subTest(action=action):
                self.assertIn(action, live)

    def test_every_shortcuts_entry_is_a_real_action(self):
        # The help lists (label, action) pairs; an action that no
        # longer exists would render a dead shortcut row.
        shortcuts = set(_shortcut_labels())
        for action in shortcuts:
            with self.subTest(action=action):
                name = action.split(".", 1)[-1]
                self.assertTrue(
                    self.window.action_group.lookup_action(name)
                    or name.startswith("scope-"),
                    f"{action} is in SHORTCUT_GROUPS but not registered",
                )


if __name__ == "__main__":
    unittest.main()
