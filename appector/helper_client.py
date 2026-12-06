"""Client for the privileged helper (user side). See ADR-0003.

Spawns `pkexec /usr/lib/appector/appector-helper <action>`, writes one JSON
request to its stdin and reads JSON-lines events from its stdout. Every
event must carry the request's nonce and the expected monotonically
increasing sequence number (S-04): a missing or foreign nonce, a broken
sequence, or a non-JSON line terminates the session with
HelperProtocolError, so spoofed output from package maintainer scripts
can never forge a result.

Fails fast with a clear error when pkexec or the helper is unavailable —
the old code paths silently ran unprivileged and failed late, after
backups had already been made.
"""

import json
import os
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from .plans import Plan
from ._proc import _format_apt_lock_error, apt_lock_held

HELPER_PATH = Path("/usr/lib/appector/appector-helper")
HELPER_ENV_OVERRIDE = "APECTOR_HELPER"

HELPER_TIMEOUT = 3600

# Helper actions that touch APT/dpkg and therefore contend for its locks.
# Snap/Flatpak actions are excluded: they never take the dpkg lock.
APT_HELPER_ACTIONS = frozenset(
    {"install-deb", "remove-apt", "purge-residual", "apt-autoremove", "apt-upgrade"}
)


class HelperUnavailable(RuntimeError):
    """pkexec or the helper is not installed; nothing was executed."""


class HelperProtocolError(HelperUnavailable):
    """The helper produced a malformed, spoofed, or out-of-sequence response.

    A subclass of HelperUnavailable so every call site that already
    fast-fails on an unusable helper also surfaces a protocol violation
    as an operation failure (toast + state reset) instead of letting it
    strand a flow.
    """


@dataclass
class HelperResult:
    ok: bool
    message: str
    events: list[dict] = field(default_factory=list)
    returncode: int | None = None


def helper_path() -> Path | None:
    """Locate the helper: the APECTOR_HELPER override, then the system path."""
    override = os.environ.get(HELPER_ENV_OVERRIDE)
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise HelperUnavailable(
            f"APECTOR_HELPER is set to {override}, which is not an executable "
            "file. Point it at the appector-helper program or unset it."
        )
    if HELPER_PATH.is_file() and os.access(HELPER_PATH, os.X_OK):
        return HELPER_PATH
    return None


def _verify_helper_binary(path: Path) -> None:
    """HELPER-1: verify the helper binary's ownership and mode at startup.

    Raises HelperUnavailable with a clear message when the binary is not
    owned by root, is group/world-writable, or has mode bits above 0755.
    This check prevents a compromised or replaced binary from being used
    silently — a Trojan helper could bypass all polkit actions.

    Skipped for override paths (APECTOR_HELPER set): development builds
    are owned by the developer, not root.
    """
    try:
        st = path.stat()
    except OSError:
        return  # already handled upstream (helper_path returned None)

    import stat

    # Must be owned by root.
    if st.st_uid != 0:
        raise HelperUnavailable(
            f"The Appector helper at {path} is not owned by root (uid "
            f"{st.st_uid}). Re-installing the appector package should "
            "restore the correct ownership."
        )
    # Must not be group- or world-writable.
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise HelperUnavailable(
            f"The Appector helper at {path} is group- or world-writable "
            f"(mode {oct(stat.S_IMODE(st.st_mode))}). Re-installing the "
            "appector package should restore the correct permissions."
        )
    # Mode must not exceed 0755 (no setgid, no sticky, no extra write bits).
    allowed = stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
    if stat.S_IMODE(st.st_mode) & ~allowed:
        raise HelperUnavailable(
            f"The Appector helper at {path} has unexpected mode bits "
            f"({oct(stat.S_IMODE(st.st_mode))}). Re-installing the "
            "appector package should restore the correct permissions."
        )


def require_helper() -> Path:
    path = helper_path()
    if path is None:
        raise HelperUnavailable(
            "The privileged Appector helper is not installed. Install the "
            "appector .deb package (it ships /usr/lib/appector/appector-helper "
            "and the polkit policy), or set APECTOR_HELPER to the helper's "
            "path for development."
        )
    # HELPER-1: verify ownership and mode for the system-installed binary.
    # Skip the check for override paths (APECTOR_HELPER set) so development
    # builds, which are owned by the developer, still work.
    if not os.environ.get(HELPER_ENV_OVERRIDE):
        _verify_helper_binary(path)
    if shutil.which("pkexec") is None and os.geteuid() != 0:
        raise HelperUnavailable(
            "pkexec is required to run privileged Appector operations, but it "
            "is not installed. Install policykit-1 or pkexec."
        )
    return path


def _plan_payload(plan: Plan | None) -> dict | None:
    if plan is None:
        return None
    return {
        "action": plan.action,
        "package_ids": list(plan.package_ids),
        "removed_preview": list(plan.removed_preview),
        "text": "",
        "plan_hash": plan.plan_hash,
    }


def _kill_process_group(process, grace_seconds: float = 5) -> None:
    """Send SIGTERM to the process group, escalate to SIGKILL after grace."""
    try:
        pgid = os.getpgid(process.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (OSError, AttributeError, ProcessLookupError):
        try:
            process.terminate()
        except OSError:
            pass
    # Wait for graceful exit, then SIGKILL if still alive.
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        try:
            pgid = os.getpgid(process.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (OSError, AttributeError, ProcessLookupError):
            try:
                process.kill()
            except OSError:
                pass


def run_helper(
    action: str,
    *,
    packages: list[str] | None = None,
    plan: Plan | None = None,
    purge: bool = False,
    files: list[dict] | None = None,
    installation: str | None = None,
    options: dict | None = None,
    output_callback: Callable[[str], None] | None = None,
    cancel: "threading.Event | None" = None,
) -> HelperResult:
    """Run one helper action and return its result.

    ``cancel`` is an optional :class:`threading.Event`.  When it is set
    while the helper is running the helper's process group receives
    SIGTERM (escalating to SIGKILL after a 5-second grace period) and
    the call returns a cancelled ``HelperResult``.

    Raises HelperUnavailable / HelperProtocolError; callers surface those
    as operation failures without any partial work.
    """
    # UX-1: advisory pre-auth probe. If the dpkg lock is already busy, say
    # so now — before polkit asks for a password for an operation that
    # would only fail afterwards. The probe is best-effort (None means
    # "could not check"): a race after this point is caught post-auth and
    # reported with the same specific message below.
    if action in APT_HELPER_ACTIONS and apt_lock_held():
        return HelperResult(
            ok=False,
            message=(
                "Another package manager is running: the APT/dpkg lock is "
                "held by another process. Wait for it to finish, then try "
                "again. (Checked before asking for authorization.)"
            ),
            events=[],
            returncode=1,
        )

    path = require_helper()

    import secrets

    nonce = secrets.token_hex(16)

    request = {
        "version": 1,
        "action": action,
        "nonce": nonce,
    }
    if packages is not None:
        request["packages"] = list(packages)
    if plan is not None:
        request["plan"] = _plan_payload(plan)
        request["plan_hash"] = plan.plan_hash
    if purge:
        request["purge"] = True
    if files is not None:
        request["files"] = files
    if installation is not None:
        request["installation"] = installation
    if options:
        request["options"] = options

    command = [str(path), action]
    if os.geteuid() != 0:
        pkexec = shutil.which("pkexec")
        if not pkexec:
            raise HelperUnavailable("pkexec is required but not installed.")
        command = [pkexec, *command]

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as error:
        raise HelperUnavailable(f"Could not start the Appector helper: {error}") from error

    try:
        if process.stdin is None or process.stdout is None:
            raise HelperProtocolError(
                "The helper process was started without usable pipes."
            )
        try:
            process.stdin.write(json.dumps(request) + "\n")
            flush = getattr(process.stdin, "flush", None)
            if callable(flush):
                flush()
            # Keep stdin open: the helper's background watcher reads
            # additional lines from it. We write a cancel message here
            # if cancellation fires, then close it.
        except (BrokenPipeError, OSError):
            # The helper rejected the request before reading everything, or
            # refused to run; the result event tells us which.
            pass

        # CANCEL-1: a background watcher thread polls the cancel event and
        # kills the helper's process group so the main read loop unblocks.
        # It also enforces HELPER_TIMEOUT as a hard deadline.
        _cancelled_flag = threading.Event()

        def _cancel_watcher():
            deadline = HELPER_TIMEOUT  # seconds
            elapsed = 0.0
            poll_interval = 0.25
            while not _cancelled_flag.wait(timeout=poll_interval):
                elapsed += poll_interval
                # Explicit cancellation requested.
                if cancel is not None and cancel.is_set():
                    _cancelled_flag.set()
                    # CANCEL-1 (1a): send a cancel message to the helper's
                    # stdin before killing the process group so the helper
                    # has a chance to clean up gracefully.
                    try:
                        if process.stdin and not process.stdin.closed:
                            process.stdin.write('{"type":"cancel"}\n')
                            flush = getattr(process.stdin, "flush", None)
                            if callable(flush):
                                flush()
                            process.stdin.close()
                    except (BrokenPipeError, OSError, ValueError):
                        pass
                    _kill_process_group(process, grace_seconds=5)
                    return
                # Hard deadline enforcement.
                if elapsed >= deadline:
                    _cancelled_flag.set()
                    _kill_process_group(process, grace_seconds=5)
                    return

        _watcher = threading.Thread(
            target=_cancel_watcher, daemon=True, name="helper-cancel-watcher"
        )
        _watcher.start()

        events: list[dict] = []
        result_event = None
        expected_seq = 1

        def violation(detail):
            # S-04: a protocol violation terminates the session — kill the
            # helper's process group (it was started with
            # start_new_session=True) so a misbehaving or spoofed helper
            # cannot keep running after we walk away.
            _cancelled_flag.set()
            _kill_process_group(process, grace_seconds=0)
            raise HelperProtocolError(
                f"Protocol violation from the Appector helper: {detail}"
            )

        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                violation(f"non-event line {line[:80]!r}")
            if not isinstance(event, dict):
                violation(f"non-object event {line[:80]!r}")
            if event.get("nonce") != nonce:
                # Missing or foreign nonce (S-04): never accepted.
                violation("event with a missing or mismatched nonce")
            if event.get("seq") != expected_seq:
                violation(
                    f"event sequence broke: expected {expected_seq}, "
                    f"got {event.get('seq')!r}"
                )
            expected_seq += 1
            if event.get("type") == "output" and output_callback is not None:
                try:
                    output_callback(str(event.get("line", "")))
                except Exception:
                    pass
            events.append(event)
            if event.get("type") == "result":
                result_event = event
                break

        try:
            stderr = process.stderr.read() if process.stderr else ""
        except (OSError, ValueError):
            stderr = ""
        try:
            returncode = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            returncode = process.wait()

        # Stop the watcher thread now that the process has exited.
        _cancelled_flag.set()
        _watcher.join(timeout=1.0)

        # CANCEL-1: if cancellation fired (either via the event or by
        # watcher intervention) return a cancelled result instead of a
        # protocol error or a stale result from a half-read session.
        if cancel is not None and cancel.is_set():
            return HelperResult(
                ok=False,
                message="Operation cancelled.",
                events=events,
                returncode=returncode,
            )
        # Deadline enforcement: the watcher may have killed the process even
        # without an explicit cancel event.
        if _cancelled_flag.is_set() and result_event is None:
            return HelperResult(
                ok=False,
                message=(
                    f"The Appector helper did not complete within "
                    f"{HELPER_TIMEOUT} seconds and was terminated."
                ),
                events=events,
                returncode=returncode,
            )

        if result_event is None:
            detail = (stderr or "").strip()
            raise HelperProtocolError(
                "The Appector helper did not return a result."
                + (f"\n{detail}" if detail else "")
            )

        result = HelperResult(
            ok=bool(result_event.get("ok")),
            message=str(result_event.get("message", "")),
            events=events,
            returncode=result_event.get("returncode", returncode),
        )
        if not result.ok:
            # UX-1: a lock failure that slipped past the pre-auth probe (the
            # lock was taken while the polkit prompt was open) gets the
            # specific "another package manager" message instead of raw
            # apt output; non-lock failures pass through unchanged.
            result.message = _format_apt_lock_error(result.message)
        return result
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass


# ---------------------------------------------------------------------------
# High-level operations used by actions.py / residual.py / window.py
# ---------------------------------------------------------------------------


def install_deb(files, output_callback=None) -> HelperResult:
    """files: list of {"path": absolute path, "sha256": reviewed digest}."""
    return run_helper(
        "install-deb",
        files=files,
        output_callback=output_callback,
    )


def remove_apt(packages, plan, purge=False, output_callback=None,
               cancel=None) -> HelperResult:
    return run_helper(
        "remove-apt",
        packages=packages,
        plan=plan,
        purge=purge,
        output_callback=output_callback,
        cancel=cancel,
    )


def purge_residual(packages, plan, skip_unreadable_backup=False,
                   output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "purge-residual",
        packages=packages,
        plan=plan,
        options={"skip_unreadable_backup": bool(skip_unreadable_backup)},
        output_callback=output_callback,
        cancel=cancel,
    )


def remove_snap(packages, output_callback=None, cancel=None) -> HelperResult:
    return run_helper("remove-snap", packages=packages, output_callback=output_callback,
                      cancel=cancel)


def remove_flatpak_system(packages, installation=None, output_callback=None,
                          cancel=None) -> HelperResult:
    return run_helper(
        "remove-flatpak-system",
        packages=packages,
        installation=installation,
        output_callback=output_callback,
        cancel=cancel,
    )


def apt_autoremove(plan, output_callback=None, cancel=None) -> HelperResult:
    return run_helper("apt-autoremove", plan=plan, output_callback=output_callback,
                      cancel=cancel)


def apt_upgrade(packages, plan, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "apt-upgrade", packages=packages, plan=plan, output_callback=output_callback,
        cancel=cancel,
    )


def flatpak_update_system(packages, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "flatpak-update-system", packages=packages, output_callback=output_callback,
        cancel=cancel,
    )
