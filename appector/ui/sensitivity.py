"""One place that decides which window actions are available.

Each handler used to compute its own buttons' sensitivity inline, which is how
a button can stay enabled while work is running, or stay disabled after the
work finished. This module turns the counts the window already tracks into one
immutable state; the selection handler, the marked-items handler and the
context menu read it, so the table is testable without a display and the
planned flow coordinator has a single input to drive (CONCUR-1).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class UiSensitivity:
    """What the user may do right now, derived only from the counts."""

    mark: bool = False
    unmark: bool = False
    unmark_visible: bool = False
    action_bar: bool = False
    remove_marked: bool = False
    remove_revealer: bool = False
    marked_only: bool = False
    clear_marks: bool = False


def sensitivity_state(
    *,
    selected_count=0,
    selected_marked_count=0,
    marked_keys=0,
    removable_marked=0,
):
    """Derive the action table.

    A selection enables Mark and reveals the action bar; only marked rows can
    be unmarked. The remove button and its bar need a *removable* marked item —
    marks for packages the policy refuses must not enable a removal preview —
    while the "marked only" filter and Clear all need any mark at all.
    """

    return UiSensitivity(
        mark=selected_count > 0,
        unmark=selected_marked_count > 0,
        unmark_visible=selected_marked_count > 0,
        action_bar=selected_count > 0,
        remove_marked=removable_marked > 0,
        remove_revealer=removable_marked > 0,
        marked_only=marked_keys > 0,
        clear_marks=marked_keys > 0,
    )
