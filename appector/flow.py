"""One flow's lifecycle state (CANCEL-1, R2 §5).

Every operation that can mutate the system — a batch removal, an APT
upgrade, an install — owns one `Flow`. The GUI, the workers and the
`FlowCoordinator` ask this object what is allowed instead of each keeping
their own booleans, which is what let the old Cancel button repaint the
dialog while the worker kept running.

The states and their only legal transitions:

    IDLE -> PREPARING -> AWAITING_CONFIRMATION -> RUNNING -> terminal
      \\         \\                \\               |
       `-------- CANCELLED <-----`               `-> CANCELLING -> terminal
                  |
                  `-> SUCCEEDED (preview-only flows: they complete
                      without ever mutating anything)

Terminal states are SUCCEEDED, FAILED, PARTIALLY_COMPLETED and CANCELLED.
"Cancelled" is never shown early: a cancel during RUNNING enters CANCELLING
and only the worker's terminal report can finish it, as CANCELLED when
nothing completed or PARTIALLY_COMPLETED otherwise.

GTK-free on purpose: the rules are the part worth testing.
"""

from enum import Enum


class FlowState(str, Enum):
    IDLE = "idle"
    PREPARING = "preparing"
    AWAITING_CONFIRMATION = "awaiting-confirmation"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PARTIALLY_COMPLETED = "partially-completed"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {
        FlowState.SUCCEEDED,
        FlowState.FAILED,
        FlowState.PARTIALLY_COMPLETED,
        FlowState.CANCELLED,
    }
)

# States where the user may ask to stop. RUNNING cancels asynchronously
# (through CANCELLING); the earlier two have not mutated anything yet.
CANCELLABLE_STATES = frozenset(
    {FlowState.PREPARING, FlowState.AWAITING_CONFIRMATION, FlowState.RUNNING}
)

_ALLOWED = {
    FlowState.IDLE: {FlowState.PREPARING},
    FlowState.PREPARING: {
        FlowState.AWAITING_CONFIRMATION,
        FlowState.CANCELLED,
        FlowState.FAILED,
        # Preview-only flows (update check, list refresh, a review
        # preview) complete without a mutating phase: success straight
        # from PREPARING. Mutating flows still have to walk
        # confirmation -> running before they may report success.
        FlowState.SUCCEEDED,
    },
    FlowState.AWAITING_CONFIRMATION: {
        FlowState.RUNNING,
        FlowState.CANCELLED,
        FlowState.FAILED,
    },
    FlowState.RUNNING: {
        FlowState.CANCELLING,
        FlowState.SUCCEEDED,
        FlowState.FAILED,
    },
    FlowState.CANCELLING: {
        FlowState.CANCELLED,
        FlowState.PARTIALLY_COMPLETED,
        FlowState.FAILED,
    },
    FlowState.SUCCEEDED: {FlowState.IDLE},
    FlowState.FAILED: {FlowState.IDLE},
    FlowState.PARTIALLY_COMPLETED: {FlowState.IDLE},
    FlowState.CANCELLED: {FlowState.IDLE},
}


class InvalidTransition(RuntimeError):
    """A state change the flow does not allow."""


class Flow:
    """The state machine for one operation.

    ``on_change`` (optional) is called with this flow after every state
    change; the :class:`FlowCoordinator` uses it to broadcast transitions
    to the UI. It must not raise — a broken observer never breaks the
    state machine itself.
    """

    def __init__(self, on_change=None):
        self._state = FlowState.IDLE
        self._on_change = on_change

    @property
    def state(self) -> FlowState:
        return self._state

    def _set_state(self, new_state: FlowState) -> None:
        self._state = new_state
        if self._on_change is not None:
            try:
                self._on_change(self)
            except Exception:  # observers must not break flows
                pass

    @property
    def terminal(self) -> bool:
        return self._state in TERMINAL_STATES

    @property
    def cancelling(self) -> bool:
        return self._state is FlowState.CANCELLING

    @property
    def cancellable(self) -> bool:
        return self._state in CANCELLABLE_STATES

    @property
    def close_allowed(self) -> bool:
        """Closing the progress window: only a terminal flow may close.

        Decided 2026-12-06: closing is blocked while a task runs; the user
        must cancel first, and cancellation finishes before the window goes.
        """
        return self.terminal

    def _move(self, new_state: FlowState) -> None:
        if new_state not in _ALLOWED[self._state]:
            raise InvalidTransition(
                f"{self._state.value} -> {new_state.value} is not allowed"
            )
        self._set_state(new_state)

    # -- forward transitions ---------------------------------------------

    def start(self) -> None:
        """Begin preparing (scan, preview, simulation, review)."""
        self._move(FlowState.PREPARING)

    def ask_confirmation(self) -> None:
        self._move(FlowState.AWAITING_CONFIRMATION)

    def start_running(self) -> None:
        """The first mutating call starts."""
        self._move(FlowState.RUNNING)

    def succeed(self) -> None:
        self._move(FlowState.SUCCEEDED)

    def fail(self) -> None:
        """Terminal failure, from any non-terminal state."""
        if self.terminal:
            raise InvalidTransition(
                f"{self._state.value} -> failed is not allowed"
            )
        self._set_state(FlowState.FAILED)

    # -- cancellation ----------------------------------------------------

    def request_cancel(self) -> bool:
        """Ask to stop. Returns False when nothing is cancellable.

        Idempotent while CANCELLING: the second click is a no-op rather than
        an error, because the button can still receive clicks while the
        worker finishes.
        """
        if self._state is FlowState.CANCELLING:
            return False
        if self._state in (FlowState.PREPARING, FlowState.AWAITING_CONFIRMATION):
            # Nothing has mutated the system yet.
            self._move(FlowState.CANCELLED)
            return True
        if self._state is FlowState.RUNNING:
            self._move(FlowState.CANCELLING)
            return True
        return False

    def finish_cancelled(self, completed: int = 0) -> None:
        """Finish a cancellation from the worker's terminal report.

        ``completed`` is the number of items that finished before the stop
        took effect. Partial work is never reported as "cancelled": it is
        PARTIALLY_COMPLETED so the summary can list completed, failed and
        not-started items separately.
        """
        if self._state is not FlowState.CANCELLING:
            raise InvalidTransition(
                f"{self._state.value} -> finish_cancelled is not allowed"
            )
        self._set_state(
            FlowState.PARTIALLY_COMPLETED if completed > 0 else FlowState.CANCELLED
        )

    # -- reuse -----------------------------------------------------------

    def reset(self) -> None:
        """Return to IDLE after a terminal state (dialog acknowledged)."""
        self._move(FlowState.IDLE)


class FlowCoordinator:
    """The app-wide gate for operations (CONCUR-1).

    One flow at a time: :meth:`begin` starts a :class:`Flow` only when no
    other flow is held, and returns ``None`` while one is active — the
    caller turns that into the inline toast ("another operation is still
    running") instead of each entry point keeping its own guard flags.

    A started flow is *held* until :meth:`release` drops it, which only
    works from a terminal state. That is deliberate: the dialog closing
    is what releases the gate, so a failed-but-still-displayed flow
    cannot be silently superseded by a new one.

    Observers registered with :meth:`observe` are called with this
    coordinator on every transition (and on begin/release), which is how
    the reactive sensitivity table (CONCUR-1 step 2) stays current
    without handlers toggling buttons themselves.

    GTK-free on purpose: the gate and its rules are worth testing without
    a display.
    """

    def __init__(self):
        self._flow: Flow | None = None
        self._kind: str | None = None
        self._dialog = None
        self._observers: list = []

    # -- observation -----------------------------------------------------

    def observe(self, callback):
        """Register *callback(coordinator)* for every change; returns it."""
        self._observers.append(callback)
        return callback

    def _notify(self) -> None:
        for callback in tuple(self._observers):
            try:
                callback(self)
            except Exception:  # a broken observer must not stop the flow
                pass  # or the other observers

    # -- state -----------------------------------------------------------

    @property
    def flow(self) -> Flow | None:
        """The held flow, or None while idle."""
        return self._flow

    @property
    def kind(self) -> str | None:
        """What the held flow is doing (e.g. "removal"), for the toast."""
        return self._kind

    @property
    def busy(self) -> bool:
        """True from a successful :meth:`begin` until :meth:`release`."""
        return self._flow is not None

    @property
    def dialog(self):
        """The flow's progress dialog — the one window (CONCUR-1).

        Workers capture their dialog in a closure instead of reading a
        shared attribute; this slot exists for crash recovery
        (``_worker_failed``) and for tests, and is only ever written
        between a successful :meth:`begin` and :meth:`release`, so two
        flows can never own it at once.
        """
        return self._dialog

    def attach_dialog(self, dialog) -> None:
        """Bind *progress dialog* to the held flow; one at a time.

        A flow may move through several dialogs (a prepare dialog, then
        the execution dialog) — but only sequentially: attaching over a
        dialog that is still running raises, while a finished one may be
        replaced.
        """
        if self._flow is None:
            raise InvalidTransition("no flow is active")
        current = self._dialog
        if current is not None and not getattr(current, "finished", False):
            raise InvalidTransition("the active flow already has a dialog")
        self._dialog = dialog

    # -- lifecycle -------------------------------------------------------

    def begin(self, kind) -> Flow | None:
        """Start a flow of *kind*; None when another flow is active."""
        if self._flow is not None:
            return None
        self._kind = str(kind)
        # start() moves IDLE -> PREPARING and notifies through the hook,
        # so observers see exactly one change for a begin.
        self._flow = Flow(on_change=lambda _flow: self._notify())
        self._flow.start()
        return self._flow

    def release(self) -> bool:
        """Drop the held flow; only a terminal flow may be released.

        Returns False when nothing is held. Raises InvalidTransition when
        the flow is still live — releasing early would let a second flow
        start while the first one is still mutating the system.
        """
        if self._flow is None:
            return False
        if not self._flow.terminal:
            raise InvalidTransition(
                f"cannot release a flow in {self._flow.state.value}"
            )
        self._flow = None
        self._kind = None
        self._dialog = None
        self._notify()
        return True
