"""Client for the privileged helper (user side). See ADR-0003.

Spawns `pkexec /usr/lib/appector/appector-helper <action>`, writes one JSON
request to its stdin and reads JSON-lines events from its stdout. Events
whose nonce does not match the request's, or whose sequence number is not
consecutive, end the session, so spoofed output from package maintainer
scripts cannot forge a result.

Fails fast with a clear error when pkexec or the helper is unavailable —
the old code paths silently ran unprivileged and failed late, after
backups had already been made.
"""

import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from ._proc import _log_action

from .plans import Plan

HELPER_PATH = Path("/usr/lib/appector/appector-helper")
HELPER_ENV_OVERRIDE = "APECTOR_HELPER"

HELPER_TIMEOUT = 3600

# CANCEL-1 (decision 2026-12-06): after asking the helper to cancel, wait
# this long for its terminal result before stopping the pkexec/helper group.
CANCEL_GRACE_SECONDS = 15

# An installed helper that predates the cancel protocol reads stdin to EOF
# before it runs anything. When a cancel token is supplied the pipe must stay
# open, so if no start event arrives within this window the pipe is closed to
# let such a helper run; cancellation then falls back to stopping the group.
CANCEL_HANDSHAKE_SECONDS = 45

# pkexec exits 126 when it refuses to run the helper: no matching policy
# action, or the authentication prompt was dismissed. Older installs whose
# policy lacks a newer action show up exactly this way.
_AUTHORIZATION_DENIED_EXIT_CODES = (126, 127)

# polkit reports a dismissed prompt differently from a refusal: a cancel is
# "dismissed", while a policy that has no action for argv1 is "Not
# authorized". They need different advice, so keep the markers apart.
_PROMPT_DISMISSED_MARKERS = (
    "request dismissed",
    "dismissed",
    "authentication cancelled",
    "authentication canceled",
)

_MISSING_POLICY_MARKERS = (
    "not authorized",
    "not allowed",
    "not permitted",
    "no authority",
)


def _prompt_was_dismissed(detail: str) -> bool:
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _PROMPT_DISMISSED_MARKERS)


def _looks_like_missing_policy_action(detail: str, returncode: int | None) -> bool:
    lowered = (detail or "").lower()
    if any(marker in lowered for marker in _MISSING_POLICY_MARKERS):
        return True
    if _prompt_was_dismissed(detail):
        return False
    return returncode in _AUTHORIZATION_DENIED_EXIT_CODES


class HelperUnavailable(RuntimeError):
    """pkexec or the helper is not installed; nothing was executed."""


class HelperProtocolError(RuntimeError):
    """The helper produced a malformed or spoofed response."""


@dataclass
class HelperResult:
    ok: bool
    message: str
    events: list[dict] = field(default_factory=list)
    returncode: int | None = None
    cancelled: bool = False


# An installed helper that predates an action rejects it by name: its
# polkit policy authorizes the generic run, so pkexec lets it through and
# the old action table does the refusing. That is a package/version
# mismatch the user cannot fix by retrying, so the raw rejection is
# rewritten once, here, for every action instead of per consumer.
_UNKNOWN_ACTION_RE = re.compile(
    r"^Rejected: Unknown action: '(?P<action>[A-Za-z0-9._+-]+)'\.?$"
)


def _curate_rejection(message: str) -> str:
    """Replace an old helper's unknown-action rejection with advice.

    Any other rejection (bad nonce, refused plan, …) passes through
    untouched: only the version-mismatch signature is rewritten.
    """
    match = _UNKNOWN_ACTION_RE.match((message or "").strip())
    if match is None:
        return message
    action = match.group("action")
    return (
        f"The installed Appector helper does not know the {action!r} "
        "action, so nothing ran. The installed Appector package is "
        "older than this version of the app; upgrade the Appector "
        "package and retry."
    )


def helper_path() -> Path | None:
    """Locate the helper: the APECTOR_HELPER override, then the system path."""
    override = os.environ.get(HELPER_ENV_OVERRIDE)
    if override:
        _log_action(f"APECTOR_HELPER override used: {override}")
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


def _kill_process_group(process) -> None:
    """Stop the helper and anything it spawned (apt-get, dpkg)."""
    pid = getattr(process, "pid", None)
    if pid is not None:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        process.kill()
    except (OSError, AttributeError):
        pass


def _fail_session(process, message) -> None:
    """Stop a protocol-violating helper session and report why."""
    _kill_process_group(process)
    # Reap it: a killed-but-unwaited child would linger as a zombie until
    # the garbage collector ran, and the next session should not inherit it.
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    raise HelperProtocolError(message)


def _verify_helper_installation(path: Path) -> None:
    """HELPER-1: refuse a helper that root did not install, or others can edit.

    A helper that replaced, or that the invoking user can write, is exactly
    the binary root should not execute. The APECTOR_HELPER override is an
    explicit developer choice and is not subject to these checks.
    """
    try:
        info = path.stat()
    except OSError as error:
        raise HelperUnavailable(
            f"Could not inspect the Appector helper at {path}: {error}"
        ) from error

    problems = []
    if not stat.S_ISREG(info.st_mode):
        problems.append("is not a regular file")
    if info.st_uid != 0:
        problems.append("is not owned by root")
    if info.st_mode & 0o7777 & ~0o755:
        problems.append(
            "is writable by group or others, or carries set-id/setgid bits"
        )
    if not info.st_mode & stat.S_IXUSR:
        problems.append("is not executable")
    if problems:
        raise HelperUnavailable(
            f"Refusing to run the Appector helper at {path}: it "
            + ", ".join(problems)
            + ". Reinstall the package (sudo apt install --reinstall "
            "appector) and try again."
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
    if not os.environ.get(HELPER_ENV_OVERRIDE):
        _verify_helper_installation(path)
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
        "effects": list(plan.effects),
        "cap_override": plan.cap_override,
    }


def run_helper(
    action: str,
    *,
    packages: list[str] | None = None,
    plan: Plan | None = None,
    purge: bool = False,
    files: list[dict] | None = None,
    installation: str | None = None,
    backup_dir: str | None = None,
    options: dict | None = None,
    output_callback: Callable[[str], None] | None = None,
    cancel: threading.Event | None = None,
) -> HelperResult:
    """Run one helper action and return its result.

    Raises HelperUnavailable / HelperProtocolError; callers surface those
    as operation failures without any partial work.
    """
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
    if backup_dir is not None:
        request["backup_dir"] = backup_dir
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

    timed_out = threading.Event()

    def _on_deadline():
        timed_out.set()
        # start_new_session made the helper its own group leader.
        _kill_process_group(process)

    watchdog = threading.Timer(HELPER_TIMEOUT, _on_deadline)
    watchdog.daemon = True
    watchdog.start()

    started = threading.Event()
    acknowledged = threading.Event()
    cancel_requested = threading.Event()

    try:
        if process.stdin is None or process.stdout is None:
            raise HelperProtocolError(
                "The helper process was started without usable pipes."
            )
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            if cancel is None:
                process.stdin.close()
        except (BrokenPipeError, OSError):
            # The helper rejected the request before reading everything, or
            # refused to run; the result event tells us which.
            pass

        if cancel is not None:
            def _wait_for_start():
                if started.wait(CANCEL_HANDSHAKE_SECONDS):
                    return
                logging.getLogger(__name__).warning(
                    "The installed Appector helper did not announce a start "
                    "event; assuming it predates cancellation and closing its "
                    "request pipe so it can run."
                )
                try:
                    process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

            threading.Thread(
                target=_wait_for_start,
                name="appector-helper-handshake",
                daemon=True,
            ).start()

            def _watch_cancel():
                while process.poll() is None:
                    if not cancel.wait(0.2):
                        continue
                    cancel_requested.set()
                    # Give a just-arriving start event a moment to be read:
                    # otherwise a cancel racing the first event would kill
                    # the group while apt is already running, bypassing the
                    # graceful stop between packages.
                    if not started.wait(1.0):
                        # No start event yet: nothing has run, so stopping the
                        # group only dismisses the authorization prompt. For
                        # an older helper the handshake has already closed the
                        # pipe and this group stop is the only fallback.
                        _kill_process_group(process)
                        return
                    try:
                        process.stdin.write(json.dumps({"cancel": True}) + "\n")
                        process.stdin.flush()
                    except (BrokenPipeError, OSError, ValueError):
                        _kill_process_group(process)
                        return
                    if not acknowledged.wait(CANCEL_GRACE_SECONDS):
                        # The helper did not report a terminal state; stop the
                        # whole group rather than leave apt running unseen.
                        _kill_process_group(process)
                    return

            threading.Thread(
                target=_watch_cancel, name="appector-helper-cancel", daemon=True
            ).start()

        events: list[dict] = []
        result_event = None
        expected_seq = 1
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # non-JSON noise cannot be a protocol event
            if not isinstance(event, dict):
                continue
            # S-04: a missing or foreign nonce is a protocol violation, not
            # noise to ignore; the session stops instead of guessing.
            if event.get("nonce") != nonce:
                _fail_session(
                    process,
                    "The Appector helper sent an event with a missing or foreign "
                    "nonce. The session was stopped; nothing further was run.",
                )
            seq = event.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                _fail_session(
                    process,
                    "The installed Appector package is older than this version "
                    "of the app: its helper sends no event sequence numbers. "
                    "Upgrade the Appector package and retry.",
                )
            if seq != expected_seq:
                _fail_session(
                    process,
                    f"The Appector helper's event sequence broke at {seq} "
                    f"(expected {expected_seq}); refusing the session.",
                )
            expected_seq += 1
            started.set()
            if event.get("type") == "output" and output_callback is not None:
                try:
                    output_callback(str(event.get("line", "")))
                except Exception:  # a display callback must not kill the reader
                    pass
            events.append(event)
            if event.get("type") == "result":
                result_event = event
                acknowledged.set()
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

        if result_event is None and cancel_requested.is_set():
            return HelperResult(
                ok=False,
                message=(
                    "Cancellation was requested and the helper was stopped "
                    "without reporting a terminal state, so the operation "
                    "may be incomplete. If apt reports an inconsistent dpkg "
                    "state, run sudo dpkg --configure -a and retry."
                ),
                events=events,
                cancelled=True,
            )

        if result_event is None and timed_out.is_set():
            raise HelperProtocolError(
                f"The Appector helper did not finish within {HELPER_TIMEOUT:g} "
                "seconds and was stopped. The operation may be incomplete; "
                "check for a stuck apt or dpkg process before retrying."
            )

        if result_event is None:
            detail = (stderr or "").strip()
            if _prompt_was_dismissed(detail):
                raise HelperProtocolError(
                    f"Authentication for {action!r} was cancelled, so nothing "
                    "ran. Run it again and approve the prompt."
                    + (f"\n{detail}" if detail else "")
                )
            # A newer app against an older package: the installed helper and
            # its polkit policy predate this action, so pkexec refuses to run
            # it. Say that instead of reporting a bare protocol error.
            if _looks_like_missing_policy_action(detail, returncode):
                raise HelperProtocolError(
                    f"The installed Appector helper did not run {action!r}: "
                    "its polkit policy has no authorization for that action. "
                    "The installed Appector package is older than this "
                    "version of the app; upgrade the Appector package and "
                    "retry."
                    + (f"\n{detail}" if detail else "")
                )
            raise HelperProtocolError(
                "The Appector helper did not return a result."
                + (f"\n{detail}" if detail else "")
            )

        # Only the helper's own terminal flag means cancelled. If it finished
        # before acting on the request, that is a completed operation, not a
        # cancellation the UI should claim.
        cancelled = bool(result_event.get("cancelled"))
        ok = bool(result_event.get("ok")) and not cancelled
        message = str(result_event.get("message", ""))
        if not ok:
            message = _curate_rejection(message)
        return HelperResult(
            ok=ok,
            message=message,
            events=events,
            returncode=result_event.get("returncode", returncode),
            cancelled=cancelled,
        )
    finally:
        watchdog.cancel()
        # Released by the reader thread once it stops; also unblocks a
        # cancel watcher that is waiting on the grace period.
        acknowledged.set()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass


# ---------------------------------------------------------------------------
# High-level operations used by actions.py / residual.py / window.py
# ---------------------------------------------------------------------------


def install_flatpak_ref(path, sha256, output_callback=None) -> HelperResult:
    """FLATPAK-1: install one reviewed .flatpakref as root from a copy."""
    return run_helper(
        "install-flatpak-ref",
        files=[{"path": str(path), "sha256": str(sha256)}],
        output_callback=output_callback,
    )


def install_deb(files, plan=None, output_callback=None) -> HelperResult:
    """files: list of {"path": absolute path, "sha256": reviewed digest}.

    P1-C: ``plan`` is the confirmed install plan (reviewed package
    identities + the reviewed simulation's install/upgrade and removal
    sets); the helper re-simulates against the root-owned copies and
    refuses on drift, so consent is bound to the executed transaction.
    """
    return run_helper(
        "install-deb",
        files=files,
        plan=plan,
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
                   output_callback=None) -> HelperResult:
    return run_helper(
        "purge-residual",
        packages=packages,
        plan=plan,
        options={"skip_unreadable_backup": bool(skip_unreadable_backup)},
        output_callback=output_callback,
    )


def remove_snap(packages, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "remove-snap",
        packages=packages,
        output_callback=output_callback,
        cancel=cancel,
    )


def remove_snap_revisions(pairs, plan, output_callback=None,
                          cancel=None) -> HelperResult:
    """Delete confirmed superseded Snap revisions (roadmap §14 N-10).

    Only the confirmed ``name:revision`` pairs travel. The helper runs
    snapd's own ``snap remove --revision``, but only after re-listing
    the live disabled set root-side and refusing any pair that is no
    longer disabled or no longer in the plan.
    """
    return run_helper(
        "remove-snap-revision",
        packages=list(pairs),
        plan=plan,
        output_callback=output_callback,
        cancel=cancel,
    )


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
    return run_helper(
        "apt-autoremove", plan=plan, output_callback=output_callback,
        cancel=cancel,
    )


def apt_update(output_callback=None) -> HelperResult:
    """Refresh the APT package lists as root (the update check)."""
    return run_helper("apt-update", output_callback=output_callback)


def apt_upgrade(packages, plan, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "apt-upgrade", packages=packages, plan=plan,
        output_callback=output_callback, cancel=cancel,
    )


def flatpak_update_system(packages, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "flatpak-update-system", packages=packages,
        output_callback=output_callback, cancel=cancel,
    )


def snap_update(packages, output_callback=None, cancel=None) -> HelperResult:
    return run_helper(
        "snap-update", packages=packages,
        output_callback=output_callback, cancel=cancel,
    )


def apt_install(packages, plan, output_callback=None, cancel=None) -> HelperResult:
    """Install repository packages as root (restore, roadmap §6.3)."""
    return run_helper(
        "apt-install", packages=packages, plan=plan,
        output_callback=output_callback, cancel=cancel,
    )


def snap_install(packages, plan, output_callback=None, cancel=None) -> HelperResult:
    """Install snaps as root (restore, roadmap §6.3)."""
    return run_helper(
        "snap-install", packages=packages, plan=plan,
        output_callback=output_callback, cancel=cancel,
    )


def install_flatpak_system(
    packages, plan, output_callback=None, cancel=None
) -> HelperResult:
    """Install Flatpak apps into the system scope as root (roadmap §6.3)."""
    return run_helper(
        "install-flatpak-system", packages=packages, plan=plan,
        output_callback=output_callback, cancel=cancel,
    )


def restore_conffiles(
    packages, plan, backup_dir=None, output_callback=None, cancel=None
) -> HelperResult:
    """Restore conffiles from a pre-purge backup as root (roadmap Phase 6, item 6.4e).

    ``backup_dir`` is optional: without it the helper restores from the
    newest root-owned backup that contains *packages*.
    """
    return run_helper(
        "restore-conffiles", packages=packages, plan=plan,
        backup_dir=backup_dir,
        output_callback=output_callback, cancel=cancel,
    )


def undo_last_operation(packages, plan, output_callback=None, cancel=None) -> HelperResult:
    """Undo the last destructive operation (roadmap Phase 6, item 6.4g).

    The helper resolves the newest pre-purge backup root-side, so the
    location is never taken from user-writable state.
    """
    return run_helper(
        "undo-last-operation", packages=packages, plan=plan,
        output_callback=output_callback, cancel=cancel,
    )


def enable_apt_repo(repo_url, keyring_url=None, output_callback=None, cancel=None) -> HelperResult:
    """Enable an APT repository as root (roadmap Phase 6, item 6.4f).

    The plan binds the reviewed repository: the helper refuses a plan
    whose package set is not exactly this URL, so what the caller
    reviewed is what root writes.
    """
    options = {"repo_url": repo_url}
    if keyring_url is not None:
        options["keyring_url"] = keyring_url
    plan = Plan(
        action="enable-apt-repo",
        package_ids=[repo_url],
        removed_preview=[],
        text=f"Enable APT repository {repo_url}",
    )
    return run_helper(
        "enable-apt-repo",
        plan=plan,
        options=options,
        output_callback=output_callback,
        cancel=cancel,
    )


def clean_apt(rule_id, plan, output_callback=None, cancel=None) -> HelperResult:
    """Run one built-in package cleaner as root (roadmap §13.4).

    Only the rule's *id* travels: the helper owns the catalogue and the
    path/age/cap parameters, so a tampered request cannot point root at
    an arbitrary directory. The plan carries the amounts the user saw in
    the preview, and the helper refuses to run when its own
    re-measurement is larger than them.
    """
    return run_helper(
        "clean-apt",
        packages=[rule_id],
        plan=plan,
        output_callback=output_callback,
        cancel=cancel,
    )


def list_leftovers_system(cancel=None):
    """Measure the leftover folders outside every home (roadmap §14 N-9).

    Root-side because other users' homes are unreadable from here.
    Returns ``(rows, warnings)``: the rows are the helper's dicts
    (path/kind/name/files/bytes) and the warnings are the scan's notes —
    a registry that could not be read, a folder over the safety cap.
    """
    result = run_helper("list-leftovers-system", cancel=cancel)
    for event in result.events:
        if event.get("type") == "leftovers":
            rows = event.get("rows")
            if isinstance(rows, list):
                return rows, list(event.get("warnings") or [])
    raise HelperProtocolError(
        "The Appector helper returned no leftover rows, so nothing was "
        "offered for removal."
    )


def clean_leftovers_system(
    paths, plan, output_callback=None, cancel=None
) -> HelperResult:
    """Delete the confirmed system-scope leftovers (roadmap §14 N-9).

    Only the confirmed paths travel. The helper re-measures root-side,
    checks the set and the amounts against the plan, and refuses on any
    drift before a single file goes.
    """
    return run_helper(
        "clean-leftovers-system",
        packages=list(paths),
        plan=plan,
        output_callback=output_callback,
        cancel=cancel,
    )
