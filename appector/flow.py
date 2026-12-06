"""One flow's lifecycle state (CANCEL-1, R2 §5).

Every operation that can mutate the system — a batch removal, an APT
upgrade, an install — owns one `Flow`. The GUI, the workers and (later) the
`FlowCoordinator` ask this object what is allowed instead of each keeping
their own booleans, which is what let the old Cancel button repaint the
dialog while the worker kept running.

The states and their only legal transitions:

    IDLE -> PREPARING -> AWAITING_CONFIRMATION -> RUNNING -> terminal
      \\         \\                \\               |
       `-------- CANCELLED <-----`               `-> CANCELLING -> terminal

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
    """The state machine for one operation."""

    def __init__(self):
        self._state = FlowState.IDLE

    @property
    def state(self) -> FlowState:
        return self._state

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
        self._state = new_state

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
        self._state = FlowState.FAILED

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
        self._state = (
            FlowState.PARTIALLY_COMPLETED if completed > 0 else FlowState.CANCELLED
        )

    # -- reuse -----------------------------------------------------------

    def reset(self) -> None:
        """Return to IDLE after a terminal state (dialog acknowledged)."""
        self._move(FlowState.IDLE)
