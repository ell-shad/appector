"""CONCUR-1: FlowCoordinator — single-operation mutex for destructive flows.

Prevents overlapping flows that would clobber self.progress_window /
self.install_progress_window and contend for APT/dpkg locks.

Usage::

    coordinator = FlowCoordinator()

    with coordinator.acquire():
        # only one flow at a time reaches here
        ...

    # or in an async / idle-callback context:
    if not coordinator.acquire_nonblocking():
        show_toast("Another operation is in progress. Wait for it to finish.")
        return

Full button-reactivity off coordinator state (disabling action buttons while
non-idle) is deferred — TODO: wire coordinator.state to button sensitivity
toggles so destructive actions are disabled while RUNNING.
"""

import contextlib
import threading
from enum import Enum, auto


class FlowState(Enum):
    IDLE = auto()
    SIMULATING = auto()
    AWAITING_CONSENT = auto()
    APPLYING = auto()
    RUNNING = auto()
    DONE = auto()
    FAILED = auto()
    CANCELLED = auto()


class FlowBusy(RuntimeError):
    """Raised when a second concurrent acquire() is attempted while RUNNING."""


class FlowCoordinator:
    """Mutex guard for destructive application flows.

    Only one flow may be RUNNING at a time.  A second ``acquire()`` while
    RUNNING raises ``FlowBusy`` immediately (non-blocking); the caller
    should show a toast and return.

    ``acquire()`` returns a context manager that sets state to RUNNING on
    entry and back to IDLE on exit (even if the body raises).
    """

    def __init__(self, on_state_changed=None):
        self._lock = threading.Lock()
        self._state = FlowState.IDLE
        self._on_state_changed = on_state_changed

    @property
    def state(self) -> FlowState:
        with self._lock:
            return self._state

    @contextlib.contextmanager
    def _set_state(self, state):
        with self._lock:
            self._state = state
            callback = self._on_state_changed
        if callback is not None:
            callback(state)

    def set_state(self, state):
        """Move the current flow between preparation, consent, and execution."""
        if not isinstance(state, FlowState):
            raise TypeError("state must be a FlowState")
        self._set_state(state)

    @contextlib.contextmanager
    def acquire(self, state=FlowState.RUNNING):
        """Context manager for a single flow; raises FlowBusy if already running."""
        with self._lock:
            if self._state not in {FlowState.IDLE, FlowState.DONE,
                                   FlowState.FAILED, FlowState.CANCELLED}:
                raise FlowBusy(
                    "Another operation is in progress. Wait for it to finish."
                )
        self._set_state(state)
        try:
            yield
        finally:
            self._set_state(FlowState.IDLE)

    def reject_if_busy(self) -> bool:
        """Return True if another flow is running (caller should show a toast).

        Does not acquire the lock for the calling flow — use ``acquire()``
        for that.  This is a lightweight check for guard-at-the-top patterns.
        """
        with self._lock:
            return self._state is FlowState.RUNNING
