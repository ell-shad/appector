"""CONCUR-1 flow coordination (A-01 extraction).

Owns the gate helpers the window kept in its "CONCUR-1" region: how an
operation starts (``begin_flow``), how the observer dims the operation
controls (``_on_flow_changed``), and how flows reach their terminal
state (``_finish_flow``, ``_release_flow``, ``_close_flow_dialog``).

The window keeps four one-line delegates for the entry points the
other controllers and the tests reach directly; the observer itself
is wired straight to this controller (the window no longer owns
``_on_flow_changed``). The coordinator comes from
``self.window.coordinator`` — the app-wide gate (ADR/CONCUR-1).
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk

from ..._proc import _log_action
from ...flow import InvalidTransition


class FlowController:
    """Starts, finishes and releases coordinator-gated flows."""

    def __init__(self, window):
        self.window = window

    # ------------------------------------------------------------------
    # CONCUR-1: every operation starts and ends at the coordinator.

    def begin_flow(self, kind):
        """Start a coordinator-gated operation.

        Returns the new flow, or None — after an inline toast — while
        another operation still holds the gate.
        """
        flow = self.window.coordinator.begin(kind)
        if flow is None:
            active = self.window.coordinator.kind or "another operation"
            self.window.show_toast(
                f"Appector is busy with {active}; wait for it to finish."
            )
        return flow

    def _on_flow_changed(self, _flow=None):
        """React to the gate — the one place that dims operations (CONCUR-1).

        The coordinator notifies on every transition (begin, each state
        change, release), so this runs while a flow holds the gate and
        again the moment it opens. Controls that *start* an operation go
        dark while busy; when idle, the sensitivity table decides from
        the counts. Handlers no longer toggle these themselves.
        """
        busy = self.window.coordinator.busy
        for name in (
            "install",
            "cleanup_residuals",
            "check_updates",
            "check_appector_updates",
            "refresh",
            "create_backup",
            "restore_backup",
        ):
            action = getattr(self.window, f"action_{name}", None)
            if action is not None:
                action.set_enabled(not busy)
        # The refresh button is action-linked (win.refresh): enabling the
        # action re-syncs it, so the scan state gets the final word — a
        # scan may be running ungated behind another flow's report.
        if hasattr(self.window, "reload_button"):
            self.window.reload_button.set_sensitive(
                not busy and not self.window._scanning
            )
        # The count-driven removal controls recompute against the same
        # gate inside update_marked_ui (table AND idle).
        if hasattr(self.window, "remove_marked_button"):
            self.window.marks.update_marked_ui()

    def _finish_flow(self, flow, outcome, completed=0):
        """Move *flow* to its terminal state; never raises.

        ``outcome`` is ``"ok"``, ``"failed"`` or ``"cancelled"``. A cancel
        may land while the flow is still preparing (terminal at once) or
        while it is running (CANCELLING until the worker reports); both
        are handled. A flow another path already finished — or one no
        longer held by the coordinator — is left alone.
        """
        if flow is None or flow is not self.window.coordinator.flow or flow.terminal:
            return
        try:
            if outcome == "cancelled":
                flow.request_cancel()
                if not flow.terminal:
                    flow.finish_cancelled(completed)
            elif outcome == "ok":
                flow.succeed()
            else:
                flow.fail()
        except InvalidTransition:
            _log_action("FLOW_STATE_IGNORED transition=InvalidTransition")

    def _worker_failed(self, what, error):
        """U3: a crashed worker must never leave a modal window behind."""
        window = self.window
        if what == "scan":
            window._set_scanning(False)
        # CONCUR-1: the flow's dialog lives on the coordinator — the one
        # place two flows can never fight over.
        dialog = window.coordinator.dialog
        if dialog is not None:
            try:
                dialog.finish_failure(error)
            except Exception:
                try:
                    dialog.close()
                except Exception:
                    pass
        self._finish_flow(window.coordinator.flow, "failed")
        self._release_flow(window.coordinator.flow)
        # The observer re-applied the gate; a scan that is still running
        # (ungated, behind this operation) keeps the refresh dark.
        window.reload_button.set_sensitive(not window._scanning)
        window.marks.update_marked_ui()
        window.show_message(
            "Operation failed",
            f"The {what} failed unexpectedly:\n{error}",
            Gtk.MessageType.ERROR,
        )

    def _release_flow(self, expected=None):
        """Drop the held flow once its dialog is gone; never raises.

        ``expected`` names the flow this caller owns: when the gate is
        held by a *different* flow (a late close from an operation that
        already ended), this is a no-op — one flow's cleanup can never
        release another flow's gate.
        """
        if expected is not None and self.window.coordinator.flow is not expected:
            return
        try:
            self.window.coordinator.release()
        except InvalidTransition:
            # A live flow here means a finish path was skipped; ending it
            # as failed reopens the gate rather than wedging every later
            # operation behind a dialog nobody will see again.
            _log_action("FLOW_RELEASE_IGNORED transition=InvalidTransition")
            flow = self.window.coordinator.flow
            if flow is not None and not flow.terminal:
                flow.fail()
            self.window.coordinator.release()
        if getattr(self.window, "_pending_reload", False) and not self.window.coordinator.busy:
            # The gate just opened: run the refresh that was asked for
            # while an operation still held it.
            self.window._pending_reload = False
            self.window.reload()

    def _close_flow_dialog(
        self,
        dialog,
        outcome="ok",
        message="",
        partial=False,
        release=True,
        flow=None,
    ):
        """Finish the dialog's UI, then close it (CONCUR-1).

        ``Adw.Dialog.close()`` is refused while ``can-close`` is False —
        the state ``TaskProgressDialog`` starts in — so a bare ``close()``
        left the dialog on screen forever. Finishing first flips
        can-close and records the status the user sees.

        ``outcome`` is ``"ok"`` (finish_success), ``"results"``
        (finish_results), ``"failed"`` or ``"cancelled"``.

        ``release=False`` is for a phase dialog inside a longer flow (a
        prepare dialog before its review): the gate must stay closed
        until the flow itself ends. ``flow`` is the caller's flow, so the
        release only ever touches the gate this dialog belongs to.
        """
        if dialog is None:
            if release:
                self._release_flow(flow)
            return
        try:
            if outcome == "cancelled":
                dialog.finish_cancelled(message or "Cancelled.", partial=partial)
            elif outcome == "failed":
                dialog.finish_failure(message or "Failed.")
            elif outcome == "results":
                dialog.finish_results(message)
            else:
                dialog.finish_success(message or "Done.")
            dialog.close()
        except Exception:
            try:
                dialog.force_close()
            except Exception:
                pass
        if release:
            # Closing the dialog releases the gate even if the dialog's
            # own "closed" signal never fires (a force_close, a destroyed
            # window).
            self._release_flow(flow)

