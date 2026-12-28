"""Keyboard-shortcut tables shared by the accelerators and the help window.

Single source of truth: the accelerators registered with the application
and the shortcuts window are both generated from these tables, so the
help can never drift from the real bindings.
"""

SHORTCUT_ACCELERATORS = (
    # (action name, accelerators)
    ("win.toggle-search", ["<Ctrl>f"]),
    ("win.refresh", ["<Ctrl>r"]),
    ("win.install", ["<Ctrl>o"]),
    ("win.clean-package-cache", ["<Ctrl><Shift>c"]),
    ("win.storage-health", ["<Ctrl><Shift>s"]),
    ("win.cleanup-residuals", ["<Ctrl><Shift>k"]),
    ("win.show-log", ["<Ctrl>l"]),
    ("win.check-updates", ["<Ctrl>u"]),
    ("win.check-appector-updates", ["<Ctrl><Shift>u"]),
    ("win.export-app-list", ["<Ctrl><Shift>e"]),
    ("win.export-app-list-json", ["<Ctrl><Shift>j"]),
    ("win.shortcuts", ["<Ctrl>question"]),
    ("win.mark-all", ["<Ctrl>a"]),
    ("win.clear-marks", ["<Ctrl><Shift>a"]),
    # U5: a bare Delete hijacked the Delete key inside text entries, and
    # <Ctrl>a overrode select-all. Ctrl+Delete cannot clash, and the two
    # handlers additionally refuse to run while an editable has focus.
    ("win.remove-marked", ["<Ctrl>Delete"]),
)

# Grouped for the shortcuts window, in the order the groups are shown.
SHORTCUT_GROUPS = (
    (
        "General",
        (
            ("Search apps", "win.toggle-search"),
            ("Refresh installed app list", "win.refresh"),
            ("Install apps", "win.install"),
            # The chooser itself (Tools → Clean up…): the parent of every
            # cleaner row, including the residuals one below.
            ("Clean up", "win.clean-package-cache"),
            # The storage dashboard behind the header button: disk usage
            # and the biggest items on disk.
            ("Storage health", "win.storage-health"),
            # Single-source label for what the shortcut really opens:
            # the residuals dialog, now reachable as a row inside the
            # one Clean up… chooser (the old "Cleanup and residuals"
            # name belonged to the collapsed menu entry).
            ("Residual configurations", "win.cleanup-residuals"),
            ("Activity Log", "win.show-log"),
            ("Check for installed app updates", "win.check-updates"),
            ("Check for Appector updates", "win.check-appector-updates"),
            ("Export installed app list as CSV", "win.export-app-list"),
            ("Export installed app list as JSON", "win.export-app-list-json"),
            ("Keyboard shortcuts", "win.shortcuts"),
        ),
    ),
    (
        "Sidebar scope",
        (
            ("All items", "win.scope-all"),
            ("Applications only", "win.scope-apps"),
            ("System items only", "win.scope-system"),
        ),
    ),
    (
        "Selection",
        (
            ("Mark all visible", "win.mark-all"),
            ("Clear marks", "win.clear-marks"),
            ("Remove marked", "win.remove-marked"),
        ),
    ),
)

_SCOPE_ACTIONS = {
    "all": ("scope-all", "<Ctrl>1"),
    "apps": ("scope-apps", "<Ctrl>2"),
    "system": ("scope-system", "<Ctrl>3"),
}
