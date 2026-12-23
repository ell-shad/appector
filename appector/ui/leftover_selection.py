"""The checkable leftover-folder list (roadmap §13.6).

Rows live inside ``ConfirmPlanDialog``'s scrollable body, so this is a
plain box holding one list box — never a scroll window of its own
(nested scrollers fight over the wheel). Each row names the application,
its exact folder and what measuring found there; the check button is the
only control, and every toggle reports back so the dialog can refresh
its "space to be freed" row and refuse to confirm an empty selection.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from .. import cleanup
from ..app_leftovers import KIND_LABELS


class LeftoverSelection(Gtk.Box):
    """One checkable row per leftover folder, in scan order.

    ``on_changed`` is assigned after the dialog exists (the dialog needs
    this widget as its extra widget, and it needs the dialog to report
    to); it is called with no arguments on every toggle.
    """

    def __init__(self, leftovers, on_changed=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.on_changed = on_changed
        self._checks = []  # (check button, leftover)

        rows = Gtk.ListBox()
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        for leftover in leftovers:
            row = Adw.ActionRow()
            row.set_title(leftover.name)
            row.set_subtitle(
                f"{KIND_LABELS[leftover.kind]} · {leftover.path} · "
                f"{leftover.files} file(s) · "
                f"{cleanup.format_bytes(leftover.bytes)}"
            )
            # The check button is the only affordance: activating a row
            # must never change what will be deleted.
            row.set_activatable(False)
            check = Gtk.CheckButton(active=True)
            check.set_valign(Gtk.Align.CENTER)
            check.connect("toggled", self._on_toggled)
            row.add_suffix(check)
            rows.append(row)
            self._checks.append((check, leftover))
        self.append(rows)

    def _on_toggled(self, _check):
        if self.on_changed is not None:
            self.on_changed()

    def selected(self):
        """The checked leftovers, in row order."""
        return [
            leftover
            for check, leftover in self._checks
            if check.get_active()
        ]
