"""Application shutdown coordination (P2, R4 §3.4).

Closing the window or quitting the app while an operation runs would tear
down the progress dialog and the worker's UI while the helper and its
children keep mutating the system unseen. This coordinator inspects
``window.coordinator.flow`` on both paths — the window's ``close-request``
and the app's quit action — and, while a flow is active, intercepts the
request with the choice the roadmap asks for: keep Appector open, or
cancel the operation and exit.

"Cancel and Exit" travels the exact path a Cancel button click takes —
the progress dialog's ``CancelToken``, which stops the real child process
group, plus ``Flow.request_cancel()`` — and then waits on the main loop
for the flow's terminal report before quitting, so the helper and its
children are reaped first. Nothing here ever escalates a kill: dpkg keeps
the existing emergency policy in ``_proc`` and is never stopped
mid-package.

A forced teardown (a session logout killing the process, ``destroy()``
during a scan or an operation) cannot be intercepted; worker threads are
daemons and ``_proc``'s cancel/emergency machinery is what protects the
system on that path.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib

# How often the main loop re-checks that the cancelled flow reached its
# terminal state. Short enough that "Cancel and Exit" feels immediate,
# long enough to never spin.
_POLL_MS = 100

_KEEP = "keep"
_EXIT = "exit"


class ShutdownCoordinator:
    """Owns the close/quit decision while an operation holds the gate.

    One instance per main window; the flow it inspects is the app-wide
    coordinator's, so a flow started from a details window intercepts
    shutdown too.
    """

    def __init__(self, window):
        self.window = window
        # Remembered at construction: after a forced destroy the window
        # has already dropped its application, and the quit must still
        # land on the right object.
        try:
            self._application = window.get_application()
        except Exception:
            self._application = None
        self._choice = None      # the Adw.AlertDialog currently presented
        self._waiting = False    # cancel-and-exit armed, awaiting terminal
        self._exiting = False    # shutdown already handed to the app
        self._poll_source = None

    # -- state -----------------------------------------------------------

    @property
    def flow(self):
        coordinator = getattr(self.window, "coordinator", None)
        return getattr(coordinator, "flow", None)

    @property
    def busy(self) -> bool:
        """True while an operation still owes a terminal report.

        A flow that already finished but still holds the gate does not
        block shutdown: nothing is mutating the system any more.
        """
        flow = self.flow
        return flow is not None and not flow.terminal

    @property
    def waiting(self) -> bool:
        """True from "Cancel and Exit" until the flow turns terminal."""
        return self._waiting

    @property
    def exiting(self) -> bool:
        """True once the coordinator has handed shutdown to the app."""
        return self._exiting

    # -- entry points ----------------------------------------------------

    def handle_close_request(self, *_args) -> bool:
        """Window ``close-request`` hook: True blocks the close."""
        return self._intercept()

    def handle_quit(self) -> bool:
        """App quit-action hook: True means this coordinator owns the quit."""
        return self._intercept()

    def _intercept(self) -> bool:
        if self._exiting:
            # Shutdown is already running; a second request must not
            # restart it or slip past it.
            return True
        if not self.busy:
            # Idle — or the operation ended while the choice was up.
            self._discard_choice()
            return False
        if self._choice is not None or self._waiting:
            # A choice is on screen, or the exit is already in flight.
            return True
        self._ask()
        return True

    # -- the choice -------------------------------------------------------

    def _ask(self):
        """Present keep-open / cancel-and-exit over the window."""
        coordinator = getattr(self.window, "coordinator", None)
        kind = getattr(coordinator, "kind", None) or "an operation"
        dialog = Adw.AlertDialog.new(
            "Operation in progress",
            f"Appector is busy with {kind}. Closing now cancels it and "
            "discards the in-progress summary.",
        )
        dialog.add_response(_KEEP, "Keep Open")
        dialog.add_response(_EXIT, "Cancel and Exit")
        dialog.set_response_appearance(_EXIT, Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response(_KEEP)
        dialog.set_close_response(_KEEP)
        dialog.connect("response", self._on_response)
        self._choice = dialog
        try:
            dialog.present(self.window)
        except Exception:
            # No choice can be shown (a window already going away, for
            # example). Cancelling cleanly beats letting the process die
            # mid-operation: the child is stopped through the normal
            # cancel path and reaped before the app quits.
            self._choice = None
            self._begin_cancel_exit()

    def _on_response(self, dialog, response):
        if dialog is not self._choice:
            return
        self._choice = None
        if response == _EXIT:
            self._begin_cancel_exit()

    def _discard_choice(self):
        """Drop a choice the ended operation left on screen; never raises."""
        dialog, self._choice = self._choice, None
        if dialog is None:
            return
        try:
            dialog.close()
        except Exception:
            pass

    # -- cancel and exit ---------------------------------------------------

    def _begin_cancel_exit(self):
        flow = self.flow
        coordinator = getattr(self.window, "coordinator", None)
        progress = getattr(coordinator, "dialog", None)
        # The progress dialog owns the CancelToken wired to the runner;
        # reuse the Cancel button's path so shutdown stops the real child
        # exactly like a user click would.
        request_cancel = getattr(progress, "request_cancel", None)
        if callable(request_cancel):
            try:
                request_cancel()
            except Exception:
                pass  # the flow-level cancel below is the backstop
        if flow is not None and not flow.terminal:
            try:
                flow.request_cancel()
            except Exception:
                pass
        if flow is None or flow.terminal:
            # Nothing was running, or it ended while the choice was up.
            self._finish()
            return
        self._waiting = True
        self._poll_source = GLib.timeout_add(_POLL_MS, self._poll_until_terminal)

    def _poll_until_terminal(self):
        flow = self.flow
        if flow is None or flow.terminal:
            self._poll_source = None
            self._finish()
            return False
        return True

    def cancel_pending(self):
        """Drop an armed exit poll (window teardown); never raises.

        The poll exists to finish a shutdown that is already decided —
        tearing the window down outside that path (tests, a forced
        destroy before the exit was chosen) must not leave a timer
        firing against a dead window.
        """
        if self._poll_source is not None:
            try:
                GLib.source_remove(self._poll_source)
            except Exception:
                pass
            self._poll_source = None
        self._waiting = False

    def _finish(self):
        """The operation is over (or never ran): shut down for real."""
        if self._exiting:
            return
        self._exiting = True
        self._waiting = False
        window = self.window
        try:
            window.save_ui_state()
        except Exception:
            pass  # a half-destroyed window must not trap the process
        application = self._application
        if application is None:
            try:
                application = window.get_application()
            except Exception:
                application = None
        if application is not None:
            application.quit()
        else:
            try:
                window.destroy()
            except Exception:
                pass
