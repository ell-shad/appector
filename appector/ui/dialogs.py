"""Shared dialog helpers (A-01 extraction).

This module contains reusable dialog patterns extracted from the
controllers so they don't repeat the same consent/flow bookkeeping.
"""

from gi.repository import GLib


def confirm_flow(
    window,
    flow,
    *,
    on_declined=None,
    on_confirmed=None,
):
    """Wire a confirmation dialog to a flow's consent gate.

    This encapsulates the pattern used by every destructive action:

    1. A ``confirmed`` flag tracks whether the user pressed the confirm
       button (the dialog closes *before* the handler runs).
    2. ``flow.ask_confirmation()`` is called so the flow waits for consent.
    3. The dialog's ``"closed"`` signal runs a ``check_consent`` callback
       one idle turn later. If the flag is set, the flow continues;
       otherwise the flow is finished as ``"cancelled"`` and the gate is
       released.
    4. An optional ``on_declined`` callback runs on the decline path
       (e.g., to discard staged files for an installation review).
    5. An optional ``on_confirmed`` callback runs on the accept path,
       *after* the flag is set but *before* the dialog closes.

    Args:
        window: The ``MainWindow`` (or any object with ``_finish_flow``
            and ``_release_flow`` methods).
        flow: The ``Flow`` object, or ``None`` if no flow gate is used.
        on_declined: Optional callable invoked when the user declines.
            Called *before* the flow is finished/released.
        on_confirmed: Optional callable invoked when the user confirms.
            Called *after* the flag is set, before the dialog closes.

    Returns:
        A tuple ``(on_confirm, connect_closed)`` where:
        - ``on_confirm`` is the callable to pass as the dialog's
          ``on_confirm`` argument.
        - ``connect_closed`` is a callable that takes the dialog and
          connects its ``"closed"`` signal. Call this after creating
          the dialog.
    """
    confirmed = {"accepted": False}

    def check_consent(*_args):
        if confirmed["accepted"]:
            return False
        if flow is not None and flow.terminal:
            # A second "closed" must not discard the review or reopen
            # the gate twice: the decline path is idempotent.
            return False
        if on_declined is not None:
            on_declined()
        window._finish_flow(flow, "cancelled")
        window._release_flow(flow)
        return False

    def connect_closed(dialog):
        dialog.connect("closed", lambda *_args: GLib.idle_add(check_consent))

    if flow is not None:
        flow.ask_confirmation()

    def on_confirm():
        confirmed["accepted"] = True
        if on_confirmed is not None:
            on_confirmed()

    return on_confirm, connect_closed
