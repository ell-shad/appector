"""OpResult: one outcome shape for every operation (ASYNC-1).

Dialogs show *mapped sentences*, never raw command output. Every
operation reports an :class:`OpResult` with a fixed status vocabulary —
``ok``, ``failed``, ``cancelled``, ``drift`` — and
:func:`describe_exit` is the single place where an exit code plus
captured output becomes the user-facing message a dialog may show.

``drift`` is the ADR-0003 state: the plan the user previewed no longer
matches reality (lock busy, packages changed under us), so nothing ran.
The module is GTK-free on purpose: workers build results, the UI only
renders them.
"""

from __future__ import annotations

from dataclasses import dataclass

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_DRIFT = "drift"

# APT prints one of these when another manager (unattended-upgrades, a
# package manager, a manual apt run) holds the lists or dpkg lock.
APT_LOCK_MARKERS = (
    "could not get lock",
    "could not open lock file",
    "unable to acquire the dpkg",
    "is another process using it",
)

# Cap one mapped message so a wall of output can never reach a dialog.
_MESSAGE_LIMIT = 300


def apt_lock_busy_message(label):
    """The one wording used before and after authentication (UX-1)."""
    return (
        f"Another package manager is running right now ({label}). "
        "Nothing was changed. Wait for it to finish, then retry."
    )


def is_apt_lock_busy(message) -> bool:
    """True when ``message`` is APT complaining about a held lock."""
    lowered = (message or "").lower()
    return any(marker in lowered for marker in APT_LOCK_MARKERS)


@dataclass
class OpResult:
    """The outcome of one operation: what happened, in the user's words.

    ``message`` is always a mapped, dialog-safe sentence; ``details``
    carries the raw command output for the activity log only.
    """

    status: str = STATUS_OK
    message: str = ""
    details: str = ""
    exit_code: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    @property
    def failed(self) -> bool:
        return self.status == STATUS_FAILED

    @property
    def cancelled(self) -> bool:
        return self.status == STATUS_CANCELLED

    @property
    def drift(self) -> bool:
        return self.status == STATUS_DRIFT


def ok(message: str = "", *, details: str = "") -> OpResult:
    return OpResult(STATUS_OK, message, details)


def failed(
    message: str, *, exit_code: int | None = None, details: str = ""
) -> OpResult:
    return OpResult(STATUS_FAILED, message, details, exit_code)


def cancelled(
    message: str = "The operation was cancelled.", *, details: str = ""
) -> OpResult:
    return OpResult(STATUS_CANCELLED, message, details, 130)


def drift(message: str, *, details: str = "") -> OpResult:
    """State moved under us (ADR-0003): the run is refused, not retried."""
    return OpResult(STATUS_DRIFT, message, details)


def _first_error_line(text: str) -> str:
    """apt/dpkg's own one-line summary, if the output carries one.

    apt's per-source fetch failures (``Err:8 <url>``) put their reason on
    the indented lines beneath — a 404, a DNS failure, a TLS error.
    Quoting only the first line would show the user an error number and a
    URL with no clue why, so the reason lines are folded into the
    summary; the rest of the stream is still dropped. Only ``Err:`` blocks
    are folded: ``E:``/``W:`` summaries carry their own wording and their
    following lines belong to the next message.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        lowered = stripped.lower()
        if stripped.startswith(("E:", "W:")) or lowered.startswith(
            ("error:", "err:", "fatal:")
        ):
            if lowered.startswith("err:"):
                reasons = []
                for follow in lines[index + 1 :]:
                    if not follow.strip() or not follow[:1].isspace():
                        break
                    reasons.append(follow.strip())
                    if len(reasons) == 2:
                        break
                if reasons:
                    return f"{stripped} — {' — '.join(reasons)}"
            return stripped
    return ""


def has_fetch_error(text: str) -> bool:
    """True when apt reported a per-source fetch failure (``Err:N``).

    ``apt-get update`` can exit non-zero because one source failed while
    every other source refreshed fine; the caller needs to say that the
    lists already on disk were kept, not imply a total failure.
    """
    for line in (text or "").splitlines():
        if line.strip().lower().startswith("err:"):
            return True
    return False


def describe_exit(exit_code: int | None, output: str, operation: str) -> str:
    """Map an exit code plus captured output to one dialog-safe sentence.

    The raw output never reaches a dialog: known exit codes get their
    canonical wording, APT lock complaints become the shared busy
    message, apt's own ``E:`` summary line is quoted as the reason, and
    anything else degrades to a generic sentence carrying the exit code.
    """
    text = (output or "").strip()
    if is_apt_lock_busy(text):
        return apt_lock_busy_message(f"the {operation} run")
    if exit_code == 124:
        return f"The {operation} timed out and was stopped."
    if exit_code == 130:
        return f"The {operation} was cancelled."
    if exit_code == 127:
        return f"A command needed for the {operation} is not installed."
    line = _first_error_line(text)
    if line:
        message = f"{operation} failed: {line}"
    elif exit_code is not None:
        message = f"{operation} failed (exit code {exit_code})."
    elif text:
        # An exception carrying a curated or single-line reason (the
        # scanners raise OSError with their own fallback wording).
        message = f"{operation} failed: {text.splitlines()[0]}"
    else:
        message = f"{operation} failed."
    return message[:_MESSAGE_LIMIT]


def op_from_exit(
    exit_code: int | None, output: str, operation: str
) -> OpResult:
    """Build the :class:`OpResult` for a finished command run."""
    details = (output or "").strip()
    if exit_code == 0:
        return OpResult(STATUS_OK, "", details, 0)
    if exit_code == 130 or "command was cancelled" in details.lower():
        return OpResult(
            STATUS_CANCELLED,
            describe_exit(130, details, operation),
            details,
            exit_code,
        )
    message = describe_exit(exit_code, details, operation)
    if is_apt_lock_busy(details):
        # A held lock is state, not a failure: the transaction never ran.
        return OpResult(STATUS_DRIFT, message, details, exit_code)
    return OpResult(STATUS_FAILED, message, details, exit_code)
