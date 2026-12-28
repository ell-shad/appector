import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ._proc import (
    _log_action,
    _run_command_raw,
    _run_command_stream,
)
from .result import (
    apt_lock_busy_message,
    describe_exit,
    has_fetch_error,
    is_apt_lock_busy,
)
from . import helper_client
from .helper_client import HelperUnavailable
from .paths import appimage_dir, legacy_appimage_dir
from .plans import (
    Plan,
    check_apt_removal_plan,
    check_apt_upgrade_plan,
    over_cap_warning,
)
from .policy import (
    APT_MAX_REMOVALS,
    SINGLE_REMOVABLE_MANAGERS,
    _base_package_name,
    _format_package_list,
    _is_safe_package_id,
    _parse_apt_simulation_removed_packages,
    can_remove,
    can_remove_single,
    is_blocked,
    is_critical_apt_package_name,
)
# Flatpak surface moved to managers/flatpak.py (ADR-0002 next step);
# re-exported here so existing callers and tests keep working.
from .managers.flatpak import (  # noqa: F401
    get_flatpak_remotes,
    flathub_remote_exists,
    add_flathub_remote,
    install_flatpak_app_id,
    parse_flatpak_app_inputs,
    install_flatpak_app_id_batch,
    extract_flathub_app_id,
    parse_flatpakref_file,
    flatpakref_https_ok,
    flatpakref_review_text,
    install_flatpak_ref_file,
    install_flatpak_source,
    get_flatpak_unused_preview,
    execute_flatpak_unused_cleanup,
)
from .managers.flatpak import (  # noqa: F401
    _flatpak_install_command,
    _flatpak_is_installed,
    flatpakref_installed,
    _format_flatpak_batch_summary,
    _install_flatpak_location,
)
from .managers.flatpak import (  # noqa: F401
    FLATPAK_PROMPT_RE,
    FLATHUB_REMOTE_NAME,
    FLATPAKREF_REVIEW_FIELDS,
)
from .managers.appimage import (  # noqa: F401
    APPIMAGE_HEADER_SIZE,
    APPIMAGE_TYPE_MAGIC,
    _validate_appimage_header,
    appimage_missing_fuse_hint,
    install_appimage,
    install_appimage_batch,
)
from .managers.deb import (  # noqa: F401
    DebInstallReview,
    review_deb_batch,
    install_deb_batch,
)
from .residual import (
    _purge_backup_note,
    find_conffile_paths,
)

logger = logging.getLogger(__name__)


def app_key(app) -> str:
    manager = str(getattr(app, "manager", "") or "").strip()
    package_id = str(getattr(app, "package_id", "") or "").strip()

    return f"{manager}::{package_id}"


def get_removal_preview(app) -> str:
    manager = getattr(app, "manager", "")
    package_id = getattr(app, "package_id", "")

    if not package_id:
        return "Unknown"

    if manager in SINGLE_REMOVABLE_MANAGERS and is_blocked(app):
        return "Blocked by safety policy"

    if manager == "Flatpak":
        return f"flatpak uninstall {package_id}"

    if manager == "Snap":
        return f"snap remove {package_id}"

    if manager == "APT":
        # F-09: the preview names the path that actually runs (the helper
        # after a polkit prompt), not a `sudo` command the user never types.
        return (
            f"apt-get remove {package_id} "
            "(administrator prompt via Appector's polkit helper)"
        )

    if manager == "AppImage":
        if getattr(app, "removal_paths", None):
            return (
                "Remove the Appector launcher and managed AppImage copy:\n"
                + "\n".join(_manual_removal_paths(app))
            )
        return f"rm \"{package_id}\""

    if manager == "Manual":
        paths = _manual_removal_paths(app)
        if not paths:
            return "No safe launcher or executable files were detected."
        return "Remove these files only:\n" + "\n".join(paths)

    return "Removal preview not available"


def _format_size(byte_count):
    value = float(byte_count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def _parse_human_size(value):
    match = re.search(
        r"([0-9]+(?:[.,][0-9]+)?)\s*(B|bytes?|KiB|MiB|GiB|TiB|KB|MB|GB|TB)",
        value,
        re.IGNORECASE,
    )
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    unit = match.group(2).lower()
    power = 1000 if unit in {"kb", "mb", "gb", "tb"} else 1024
    exponent = {
        "b": 0, "byte": 0, "bytes": 0,
        "kb": 1, "kib": 1,
        "mb": 2, "mib": 2,
        "gb": 3, "gib": 3,
        "tb": 4, "tib": 4,
    }[unit]
    return int(number * power ** exponent)


def _regular_file_sizes(paths):
    total = 0
    found = False
    for value in paths:
        try:
            path = Path(value).expanduser()
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
                found = True
        except OSError:
            continue
    return total if found else None


def get_removal_size_estimate(
    apps,
    apt_package_ids=None,
    flatpak_refs_by_scope=None,
):
    """Return a qualified space estimate from package metadata or managed files."""
    apps = list(apps or [])
    total_bytes = 0
    measured = False
    apt_ids = list(dict.fromkeys(apt_package_ids or []))
    residual_conf_files = []

    for app in apps:
        manager = getattr(app, "manager", "")
        package_id = str(getattr(app, "package_id", "") or "")
        if manager == "APT":
            apt_ids.append(package_id)
        elif manager == "Leftover":
            if not _is_safe_package_id(package_id):
                continue
            try:
                result = subprocess.run(
                    [
                        "dpkg-query",
                        "-W",
                        "-f=${Conffiles}\n",
                        "--",
                        package_id,
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "LC_ALL": "C"},
                )
                if result.returncode == 0:
                    residual_conf_files.extend(
                        find_conffile_paths(result.stdout)
                    )
            except (OSError, subprocess.TimeoutExpired):
                pass
        elif manager == "Flatpak":
            installation = str(getattr(app, "installation", "") or "").strip()
            if installation:
                scope = [
                    "--user" if installation.lower() == "user"
                    else f"--installation={installation}"
                ]
            else:
                # Only when the scanner recorded no installation: the old
                # substring guess over the details text.
                details = str(getattr(app, "details", "") or "").lower()
                scope = ["--user"] if "user" in details else ["--system"]
            try:
                result = subprocess.run(
                    ["flatpak", "info", "--show-size", *scope, package_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                size = _parse_human_size(result.stdout) if result.returncode == 0 else None
                if size is not None:
                    total_bytes += size
                    measured = True
            except (OSError, subprocess.TimeoutExpired):
                pass
        elif manager == "Snap":
            snap_dir = Path("/var/lib/snapd/snaps")
            snap_sizes = _regular_file_sizes(snap_dir.glob(f"{package_id}_*.snap"))
            if snap_sizes is not None:
                total_bytes += snap_sizes
                measured = True
        elif manager in {"AppImage", "Manual"}:
            raw_paths = getattr(app, "removal_paths", None)
            if isinstance(raw_paths, str):
                paths = raw_paths.splitlines()
            elif raw_paths:
                paths = list(raw_paths)
            else:
                paths = [package_id]
            size = _regular_file_sizes(paths)
            if size is not None:
                total_bytes += size
                measured = True

    apt_ids = list(dict.fromkeys(package_id for package_id in apt_ids if _is_safe_package_id(package_id)))
    if apt_ids:
        command = [
            "dpkg-query",
            "-W",
            "-f=${binary:Package}\t${Installed-Size}\n",
            "--",
            *apt_ids,
        ]
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "LC_ALL": "C"},
            )
            if result.returncode == 0 or result.stdout:
                for line in result.stdout.splitlines():
                    _, separator, size_kib = line.partition("\t")
                    if separator and size_kib.isdigit():
                        total_bytes += int(size_kib) * 1024
                        measured = True
        except (OSError, subprocess.TimeoutExpired):
            pass

    flatpak_command = shutil.which("flatpak")
    if flatpak_command:
        for scope, refs in (flatpak_refs_by_scope or {}).items():
            for ref in dict.fromkeys(refs):
                try:
                    result = subprocess.run(
                        [
                            flatpak_command,
                            "info",
                            "--show-size",
                            scope,
                            ref,
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    size = (
                        _parse_human_size(result.stdout)
                        if result.returncode == 0
                        else None
                    )
                    if size is not None:
                        total_bytes += size
                        measured = True
                except (OSError, subprocess.TimeoutExpired):
                    continue

    config_size = _regular_file_sizes(residual_conf_files)
    if config_size is not None:
        total_bytes += config_size
        measured = True

    if not measured:
        return "Estimated space to be freed: unavailable for these items."

    note = (
        "Approximate estimate; shared dependencies, retained app data/configuration, "
        "compression, and filesystem behavior affect actual space reclaimed."
    )
    return (
        f"Estimated space that may be freed: approximately {_format_size(total_bytes)}.\n"
        f"{note}"
    )


# ------------------------------------------------------------
# Basic command execution helpers
# ------------------------------------------------------------





APT_LISTS_DIR = Path("/var/lib/apt/lists")
APT_LISTS_STALE_DAYS = 7


def apt_lists_age_days(lists_dir=None) -> float | None:
    """Age in days of the newest APT list file, or None when unknown."""
    root = Path(lists_dir) if lists_dir is not None else APT_LISTS_DIR
    try:
        newest = max(
            (entry.stat().st_mtime for entry in root.iterdir() if entry.is_file()),
            default=None,
        )
    except OSError:
        return None
    if newest is None:
        return None
    return max(0.0, (time.time() - newest) / 86400.0)


# APT lock markers and the shared busy wording moved to result.py
# (ASYNC-1): one mapping for every dialog that shows a command outcome.


# UX-1: process names that mean another package manager is working.
# /proc/<pid>/comm truncates names to 15 characters.
APT_LOCK_PROCESS_NAMES = {
    "apt": "APT",
    "apt-get": "APT",
    "aptitude": "APT",
    "dpkg": "dpkg",
    "unattended-upgr": "unattended-upgrades",
}


def _proc_comm(pid):
    """Read one process's short name (world-readable, needs no root)."""
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _cmdline(pid):
    """Read one process's command line (world-readable, needs no root)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


# UX-1: long-lived daemons whose /proc/<pid>/comm matches a package
# manager but which never take the dpkg lock. unattended-upgrade-shutdown
# is resident from boot, waiting for SIGTERM; the real unattended-upgrade
# worker shares its 15-character comm, so the two are told apart by the
# command line — only the shutdown helper runs that script. Treating it
# as busy would refuse every APT operation on a stock Ubuntu install
# (same argument as the packagekitd exclusion below).
_IDLE_DAEMON_CMDLINE_MARKERS = ("unattended-upgrade-shutdown",)


def running_package_manager():
    """UX-1: best-effort pre-auth probe for a busy APT/dpkg front end.

    Scanning ``/proc/<pid>/comm`` needs no root and no lock-file access, so
    it can run before polkit appears. Advisory only: a manager that starts
    after the probe is still caught by the post-auth lock check.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    own = os.getpid()
    for name in entries:
        if not name.isdigit() or int(name) == own:
            continue
        label = APT_LOCK_PROCESS_NAMES.get(_proc_comm(name))
        if not label:
            continue
        if any(marker in _cmdline(name) for marker in _IDLE_DAEMON_CMDLINE_MARKERS):
            continue  # idle daemon: resident at boot, holds no lock
        return label
    return None


def _refresh_apt_lists():
    """Ask the privileged helper to refresh the APT package lists.

    Returns ``(refreshed, note)``. Without a usable helper the note is
    empty: the age warning below is the fallback and already says what to
    run. A helper that ran but failed is reported, because the check would
    otherwise leave the user guessing why the lists are still old.
    """
    busy = running_package_manager()
    if busy:
        # Never ask polkit to authenticate an operation that is already
        # known to fail on the lock (UX-1).
        return False, apt_lock_busy_message(busy)
    try:
        result = helper_client.apt_update()
    except HelperUnavailable:
        return False, ""
    except helper_client.HelperProtocolError as error:
        first_line = next(
            (line.strip() for line in str(error).splitlines() if line.strip()),
            str(error),
        )
        return False, f"Refreshing the APT package lists reported a failure: {first_line}"
    if result.ok:
        return True, ""
    if "unknown action" in result.message.lower():
        return False, (
            "The installed Appector helper does not support refreshing the "
            "APT package lists; upgrade the Appector package to use fresh "
            "update data."
        )
    # ASYNC-1: handle_apt_update returns the raw run output as a payload, so
    # the mapping lives here — a held lock becomes the shared busy wording
    # (naming the holder), apt's E:/Err: line is quoted as the reason with
    # the failure detail beneath it (a bare "Err:8 <url>" told the user
    # nothing about the 404), and the rest of the stream never reaches the
    # notes list. A single failed source also says what was kept. Mapping
    # here also keeps working with an older helper that still returns raw
    # output.
    note = describe_exit(
        getattr(result, "returncode", None), result.message, "APT lists refresh"
    )
    if has_fetch_error(result.message):
        note += (
            " The package lists already on disk were kept; fix the "
            "failed source and refresh again."
        )
    return False, note


def _budgeted_timeout(deadline, cap):
    """The per-command timeout, clamped to the shared time budget.

    ``deadline`` is a ``time.monotonic()`` instant (or ``None`` for no
    budget). Returns ``None`` once the budget is spent: the caller reports
    that source as skipped instead of starting another slow command, so
    the check returns partial results with a last-checked timestamp
    rather than running for minutes (R4 §4.3).
    """
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return max(1, min(cap, int(remaining)))


def _append_needrestart_hints(notes):
    """Append which services the coming upgrades would restart (F-09).

    Only worth running when there is something to upgrade: an empty APT
    upgrade set has nothing to restart, and ``needrestart -b`` can take
    up to 90 seconds (R1 PERF-1, R2 Gap 3).
    """
    try:
        needrestart = shutil.which("needrestart")
        if not needrestart:
            return
        _rc, nr_output = _run_command_raw(
            [needrestart, "-b"],
            timeout=90,
            env_overrides={"LC_ALL": "C", "NEEDRESTART_MODE": "l"},
        )
        hints = [
            line.strip()
            for line in nr_output.splitlines()
            if line.startswith(("NEEDRESTART-SVC", "NEEDRESTART-KSTA"))
        ]
        # Surface every distinct hint: stopping at the first one hid
        # affected services behind it (F-09).
        for hint in dict.fromkeys(hints):
            notes.append(f"needrestart: {hint}")
    except OSError as error:
        logger.warning("Could not read needrestart hints: %s", error)


def check_available_updates(
    interactive=True, *, deadline=None, include_restart_hints=True
):
    """Return structured update listings from APT, Flatpak, and Snap.

    AppImages and manually installed apps are deliberately excluded: Appector
    has no updater for them, so reporting their ``.upd_info`` metadata as an
    available update would offer a selection that cannot be installed.

    ``interactive=False`` is for checks the user did not ask for: it never
    asks polkit for root, so a background check can never pop an
    authentication prompt. It keeps the stale-lists warning instead.

    ``deadline`` (a ``time.monotonic()`` instant) bounds the whole pass,
    not just one command — a background check budget (roadmap phase 2).
    ``include_restart_hints=False`` skips ``needrestart`` entirely: its
    hints are only ever shown in the results dialog.

    APT/Flatpak/Snap checks run concurrently in a thread pool (the APT
    check serializes against the apt lock inside ``_run_command_raw``).
    Each source computes its own per-command timeout from the shared
    deadline budget.

    The report carries both the dialog-facing ``checks``/``errors`` lists
    and a structured ``sources`` list (per source: count and
    ok/error/skipped/missing) that the background status model persists.
    """
    updates = []
    errors = []
    notes = []
    checks = []
    sources = []

    # Refresh APT lists if needed (interactive only). This runs before the
    # parallel checks so the APT worker sees fresh data.
    if interactive:
        age = apt_lists_age_days()
        if age is None or age >= APT_LISTS_STALE_DAYS:
            _refreshed, refresh_note = _refresh_apt_lists()
            if refresh_note:
                notes.append(refresh_note)

    def _apt_check():
        """Check APT for upgradable packages."""
        apt_command = shutil.which("apt")
        if not apt_command:
            notes.append("APT is not available on this system.")
            sources.append({"source": "APT", "count": 0, "status": "missing"})
            return

        age = apt_lists_age_days()
        if age is not None and age >= APT_LISTS_STALE_DAYS:
            notes.append(
                "The APT package lists were last refreshed "
                f"{age:.0f} days ago; authorize a package-list refresh "
                "for a current upgrade list."
            )

        apt_timeout = _budgeted_timeout(deadline, 90)
        if apt_timeout is None:
            errors.append(
                "APT update check skipped: the check ran out of its time "
                "budget before reaching this source."
            )
            sources.append({"source": "APT", "count": 0, "status": "skipped"})
            return

        returncode, output = _run_command_raw(
            [apt_command, "list", "--upgradable"],
            timeout=apt_timeout,
            env_overrides={"LC_ALL": "C"},
            uses_apt=True,
        )
        if returncode == 0:
            count = 0
            for line in output.splitlines():
                match = re.match(
                    r"^\s*([^/\s]+)/\S+\s+(\S+)\s+\S+\s+"
                    r"\[upgradable from:\s*([^\]]+)\]",
                    line,
                )
                if match:
                    package_id, new_version, old_version = match.groups()
                    updates.append({
                        "manager": "APT",
                        "scope": None,
                        "id": package_id,
                        "detail": f"{old_version} → {new_version}",
                    })
                    count += 1
            checks.append(("APT", count))
            sources.append(
                {"source": "APT", "count": count, "status": "ok"}
            )
            if include_restart_hints and count:
                _append_needrestart_hints(notes)
        else:
            errors.append(
                describe_exit(returncode, output, "APT update check")
            )
            sources.append(
                {"source": "APT", "count": 0, "status": "error"}
            )

    def _flatpak_check(scope):
        """Check one Flatpak scope, one enabled origin remote at a time.

        ``flatpak remote-ls --updates`` without a remote argument loads every
        enabled remote and aborts the whole scope if any summary cannot be
        loaded (a missing GPG key, an unreachable mirror), hiding healthy
        remotes' updates. Query the enabled origin remotes of installed refs
        separately instead: a remote that is unused, disabled or gone cannot
        contribute to ``flatpak update``, and one failing remote is reported
        beside the others' results.

        Discovery (installed origins, enabled remotes) and every per-remote
        query share the existing 120 second scope cap.
        """
        flatpak_command = shutil.which("flatpak")
        if not flatpak_command:
            return
        scope_name = scope.removeprefix("--")
        source_name = f"Flatpak ({scope_name})"
        scope_label = f"Flatpak update check ({scope_name})"
        scope_deadline = time.monotonic() + 120
        if deadline is not None:
            scope_deadline = min(scope_deadline, deadline)

        def run(args, timeout):
            return subprocess.run(
                [flatpak_command, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env={**os.environ, "LC_ALL": "C"},
            )

        def combined_output(result):
            return "\n".join(
                item.strip()
                for item in (result.stdout, result.stderr)
                if item.strip()
            )

        def record_failure(failure, operation):
            if isinstance(failure, subprocess.TimeoutExpired):
                returncode, output = 124, str(failure)
            elif isinstance(failure, OSError):
                returncode, output = None, str(failure)
            else:
                returncode, output = failure.returncode, combined_output(failure)
            errors.append(describe_exit(returncode, output, operation))

        def run_checked(args, timeout, operation):
            try:
                result = run(args, timeout)
            except (OSError, subprocess.TimeoutExpired) as error:
                record_failure(error, operation)
                return None
            if result.returncode:
                record_failure(result, operation)
                return None
            return result

        def skipped(message, status):
            errors.append(message)
            sources.append(
                {"source": source_name, "count": 0, "status": status}
            )

        timeout = _budgeted_timeout(scope_deadline, 120)
        if timeout is None:
            skipped(
                f"{scope_label} skipped: the check ran out of its time budget.",
                "skipped",
            )
            return
        listing = run_checked(
            ["list", scope, "--all", "--columns=origin"],
            timeout,
            scope_label,
        )
        if listing is None:
            sources.append(
                {"source": source_name, "count": 0, "status": "error"}
            )
            return

        origins = {
            line.strip()
            for line in listing.stdout.splitlines()
            if line.strip()
        }
        if not origins:
            checks.append((source_name, 0))
            sources.append(
                {"source": source_name, "count": 0, "status": "ok"}
            )
            return

        timeout = _budgeted_timeout(scope_deadline, 120)
        if timeout is None:
            skipped(
                f"{scope_label} skipped: the check ran out of its time budget.",
                "skipped",
            )
            return
        remotes_result = run_checked(
            ["remotes", scope, "--columns=name"], timeout, scope_label
        )
        if remotes_result is None:
            sources.append(
                {"source": source_name, "count": 0, "status": "error"}
            )
            return
        enabled_remotes = {
            line.strip()
            for line in remotes_result.stdout.splitlines()
            if line.strip()
        }
        remotes = sorted(origins & enabled_remotes)
        if not remotes:
            # Everything installed came from a disabled or removed remote;
            # Flatpak itself skips those rather than failing the whole scope.
            checks.append((source_name, 0))
            sources.append(
                {"source": source_name, "count": 0, "status": "ok"}
            )
            return

        total_count = 0
        failed = 0
        for remote in remotes:
            timeout = _budgeted_timeout(scope_deadline, 120)
            if timeout is None:
                errors.append(
                    f"{scope_label} skipped remaining remotes: the check "
                    "ran out of its time budget."
                )
                failed += 1
                break
            operation = f"Flatpak update check ({scope_name}, {remote})"
            result = run_checked(
                [
                    "remote-ls",
                    "--updates",
                    scope,
                    "--columns=application,version,branch,origin,ref",
                    "--",
                    remote,
                ],
                timeout,
                operation,
            )
            if result is None:
                failed += 1
                continue
            for line in result.stdout.splitlines():
                columns = [part.strip() for part in line.split("\t")]
                if len(columns) < 4 or columns[0].lower() in {
                    "application", "name", "id",
                }:
                    continue
                updates.append({
                    "manager": "Flatpak",
                    "scope": scope_name,
                    "id": columns[0],
                    "detail": " · ".join(columns[1:4]),
                    # N-12: the origin remote and the exact ref travel
                    # with the item so the changelog pane can query the
                    # remote directly, with no id→ref guesswork.
                    "remote": columns[3],
                    "ref": columns[4] if len(columns) > 4 else "",
                })
                total_count += 1

        checks.append((source_name, total_count))
        sources.append({
            "source": source_name,
            "count": total_count,
            "status": "ok" if not failed else "error",
        })

    def _snap_check():
        """Check Snap for updates."""
        snap_command = shutil.which("snap")
        if not snap_command:
            return
        snap_timeout = _budgeted_timeout(deadline, 120)
        if snap_timeout is None:
            errors.append(
                "Snap update check skipped: the check ran out of its time "
                "budget."
            )
            sources.append({"source": "Snap", "count": 0, "status": "skipped"})
            return
        try:
            result = subprocess.run(
                [snap_command, "refresh", "--list"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=snap_timeout,
                env={**os.environ, "LC_ALL": "C"},
            )
            if result.returncode:
                output = "\n".join(
                    item.strip()
                    for item in (result.stdout, result.stderr)
                    if item.strip()
                )
                errors.append(
                    describe_exit(
                        result.returncode, output, "Snap update check"
                    )
                )
                sources.append(
                    {"source": "Snap", "count": 0, "status": "error"}
                )
            else:
                count = 0
                for line in result.stdout.splitlines():
                    columns = line.split()
                    if not columns or columns[0].lower() in {
                        "name", "all", "no",
                    }:
                        continue
                    updates.append({
                        "manager": "Snap",
                        "scope": None,
                        "id": columns[0],
                        "detail": " ".join(columns[1:]),
                    })
                    count += 1
                checks.append(("Snap", count))
                sources.append(
                    {"source": "Snap", "count": count, "status": "ok"}
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            errors.append(
                describe_exit(
                    124
                    if isinstance(error, subprocess.TimeoutExpired)
                    else None,
                    str(error),
                    "Snap update check",
                )
            )
            sources.append(
                {"source": "Snap", "count": 0, "status": "error"}
            )

    # Run all source checks concurrently. Each thread appends to the shared
    # lists; list.append is atomic under the GIL, and each source only
    # appends to its own sections, so there is no real contention.
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(_apt_check),
            executor.submit(_flatpak_check, "--user"),
            executor.submit(_flatpak_check, "--system"),
            executor.submit(_snap_check),
        ]
        for future in as_completed(futures):
            future.result()  # Propagate any unexpected exceptions

    # Sources that are simply not installed are reported after the pool:
    # the check functions above return early when the command is missing,
    # so we add the "missing" entries here.
    if shutil.which("apt") is None:
        notes.append("APT is not available on this system.")
        sources.append({"source": "APT", "count": 0, "status": "missing"})
    if shutil.which("flatpak") is None:
        notes.append("Flatpak is not available on this system.")
        sources.append({"source": "Flatpak", "count": 0, "status": "missing"})
    if shutil.which("snap") is None:
        notes.append("Snap is not available on this system.")
        sources.append({"source": "Snap", "count": 0, "status": "missing"})

    notes.append(
        "AppImage and manually installed apps are not covered by this "
        "check; update them from their own source."
    )
    # F12: a pending reboot requirement belongs in the update report.
    if Path("/var/run/reboot-required").exists():
        reboot_note = "A system restart is required to complete recent updates."
        try:
            hint = Path("/var/run/reboot-required.pkgs").read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError:
            hint = ""
        if hint:
            reboot_note += "\nAffected: " + ", ".join(
                sorted({line.strip() for line in hint.splitlines() if line.strip()})[:15]
            )
        notes.append(reboot_note)
    return len(checks) > 0, {
        "updates": updates,
        "checks": checks,
        "errors": errors,
        "notes": notes,
        "sources": sources,
    }


def group_and_validate_updates(updates):
    """Group selected updates per (manager, scope) with id validation.

    Pure function: no subprocess, no side effects. Returns
    ``{(manager, scope): {package_id, ...}}``. Invalid or unrecognized
    entries are silently skipped.
    """
    grouped = {}
    for update in updates or []:
        manager = update.get("manager")
        scope = update.get("scope")
        package_id = str(update.get("id", ""))
        if manager == "APT" and re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9+.:_-]*", package_id
        ):
            group = ("APT", None)
        elif manager == "Flatpak" and scope in {"user", "system"} and re.fullmatch(
            r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+",
            package_id,
        ):
            group = ("Flatpak", scope)
        elif manager == "Snap" and re.fullmatch(r"[a-z0-9][a-z0-9-]*", package_id):
            group = ("Snap", None)
        else:
            continue
        grouped.setdefault(group, set()).add(package_id)
    return grouped


def prepare_available_updates(updates):
    """Group selected updates per manager and preview the APT transaction (S4).

    Returns (plans, errors). The APT group is simulated now; an upgrade that
    would REMOVE anything is refused before it can run.
    """
    grouped = group_and_validate_updates(updates)

    plans = []
    errors = []

    apt_ids = sorted(grouped.get(("APT", None), set()))
    if apt_ids:
        apt_get_command = shutil.which("apt-get")
        if not apt_get_command:
            errors.append("APT: apt-get is not available.")
        else:
            returncode, output = _run_command_raw(
                [
                    apt_get_command,
                    "--simulate",
                    "install",
                    "--only-upgrade",
                    "--",
                    *apt_ids,
                ],
                timeout=180,
                env_overrides={"LC_ALL": "C"},
                uses_apt=True,
            )
            if returncode != 0:
                # ASYNC-1: the upgrade plan's error list is dialog-facing;
                # the mapped sentence replaces raw simulation output.
                errors.append(
                    describe_exit(returncode, output, "APT upgrade simulation")
                )
            else:
                simulated_removed = _parse_apt_simulation_removed_packages(output)
                upgrade_ok, upgrade_message = check_apt_upgrade_plan(
                    simulated_removed
                )
                if not upgrade_ok:
                    errors.append(f"APT: {upgrade_message}")
                else:
                    plans.append(Plan(
                        action="apt-upgrade",
                        package_ids=apt_ids,
                        removed_preview=[],
                    ))

    for (manager, scope), ids in sorted(grouped.items()):
        if manager == "APT":
            continue
        plans.append(Plan(
            action=f"{manager.lower()}-update",
            package_ids=sorted(ids),
            removed_preview=[],
        ) if manager != "Flatpak" else Plan(
            action="flatpak-update",
            package_ids=sorted(ids),
            removed_preview=[],
        ))
        _ = scope

    return plans, errors


CANCELLED_MESSAGE = "Cancelled."
# An item the batch never began: distinct from one whose group started and
# was stopped, so a summary can report not-started work honestly.
NOT_STARTED_MESSAGE = "Not started (cancelled)."


def execute_available_updates(updates, output_callback=None, cancel=None):
    """Install selected updates using each package manager's native updater.

    S4: the APT group is re-simulated immediately before running and must
    contain no removals ("an update must not remove packages").
    """
    grouped = group_and_validate_updates(updates)

    if not grouped:
        return False, "No valid updates were selected."

    # S4: preview the APT upgrade transaction and refuse removals.
    _plans, prepare_errors = prepare_available_updates(updates)
    if prepare_errors:
        return False, "\n".join(prepare_errors)

    results = []
    failures = []
    manager_order = {"APT": 0, "Flatpak": 1, "Snap": 2}
    scope_order = {None: 0, "user": 0, "system": 1}
    for (manager, scope), package_ids in sorted(
        grouped.items(),
        key=lambda item: (
            manager_order.get(item[0][0], 99),
            scope_order.get(item[0][1], 99),
        ),
    ):
        package_ids = sorted(package_ids)
        if cancel is not None and cancel.is_set():
            failures.append(f"{manager}: cancelled before this group ran.")
            continue
        if manager == "APT":
            command = shutil.which("apt-get")
            if not command:
                failures.append("APT: apt-get is not available.")
                continue
            # S4: re-simulate immediately before the privileged run; an
            # update transaction that would remove anything is refused.
            sim_rc, sim_output = _run_command_raw(
                [
                    command,
                    "--simulate",
                    "install",
                    "--only-upgrade",
                    "--",
                    *package_ids,
                ],
                timeout=180,
                env_overrides={"LC_ALL": "C"},
                uses_apt=True,
            )
            if sim_rc != 0:
                # ASYNC-1: the summary is dialog-facing, so it carries the
                # mapped sentence (same wording the preview used above),
                # never the raw simulation output.
                failures.append(
                    describe_exit(sim_rc, sim_output, "APT upgrade simulation")
                )
                continue
            simulated_removed = _parse_apt_simulation_removed_packages(sim_output)
            upgrade_ok, upgrade_message = check_apt_upgrade_plan(simulated_removed)
            if not upgrade_ok:
                failures.append(f"APT: {upgrade_message}")
                continue
            cmd = [command, "install", "--only-upgrade", "-y", "--", *package_ids]
        elif manager == "Flatpak":
            command = shutil.which("flatpak")
            if not command:
                failures.append("Flatpak: flatpak is not available.")
                continue
            cmd = [
                command,
                "update",
                f"--{scope}",
                "--noninteractive",
                *package_ids,
            ]
        else:
            # G-06: a Snap update runs as root through the helper below,
            # so this group only needs the command to exist.
            if not shutil.which("snap"):
                failures.append("Snap: snap is not available.")
                continue

        title = f"{manager}{f' ({scope})' if scope else ''}"
        if output_callback:
            output_callback(f"Updating {title}: {', '.join(package_ids)}")
        if manager in {"APT", "Snap"} or (
            manager == "Flatpak" and scope == "system"
        ):
            # S5/S6: privileged updates go through the named helper action.
            try:
                if manager == "APT":
                    result = helper_client.apt_upgrade(
                        package_ids,
                        plan=Plan(
                            action="apt-upgrade",
                            package_ids=package_ids,
                            removed_preview=[],
                        ),
                        output_callback=output_callback,
                        # P1-B: the cancel token must reach the active
                        # group, not just the groups that have not started.
                        cancel=cancel,
                    )
                elif manager == "Snap":
                    # G-06: `snap refresh` needs root. Running it as the user
                    # only printed "access denied (try with sudo)" and never
                    # asked for a password.
                    result = helper_client.snap_update(
                        package_ids,
                        output_callback=output_callback,
                        cancel=cancel,
                    )
                else:
                    result = helper_client.flatpak_update_system(
                        package_ids,
                        output_callback=output_callback,
                        # P1-B: system Flatpak updates are as cancellable as
                        # the Snap group already is.
                        cancel=cancel,
                    )
            except (HelperUnavailable, OSError) as error:
                failures.append(f"{title}: {error}")
                continue
            if result.cancelled:
                failures.append(f"{title}: Cancelled.")
                continue
            # ASYNC-1: the helper maps its own failures, so its sentence is
            # already dialog-safe and is used verbatim.
            success, output = result.ok, result.message
        else:
            # P1-B: the user-scope Flatpak path runs unprivileged, but it is
            # still an active manager operation the Cancel button must stop.
            success, raw_output = _run_command_stream(
                cmd, output_callback, cancel=cancel
            )
            # This stream never went through the helper, so the mapping
            # happens here: one sentence, no raw output in the summary.
            output = describe_exit(None, raw_output or "", f"{title} update")
        if success:
            results.append(f"{title}: updated {len(package_ids)} item(s).")
        else:
            failures.append(output or f"{title}: Update failed.")

    summary = "\n".join(results + failures)
    return not failures, summary or "No selected updates could be run."


# ------------------------------------------------------------
# Batch .flatpakref installation
# ------------------------------------------------------------

def install_flatpak_ref_batch(
    paths,
    user_install: bool = True,
    output_callback=None,
    delete_source: bool = False,
    reviewed_fields_by_path=None,
    staged_by_path=None,
):
    """
    Installs multiple .flatpakref files sequentially.

    Returns:
        success: bool
        message: str
        number of resolved files (installed or already installed): int
    """

    if not paths:
        return True, "Installed (0): none\nAlready installed (0): none\nFailed (0): none", 0

    total = len(paths)
    installed = []
    already_installed = []
    failures = []
    success_count = 0
    source_file_results = []

    for index, path in enumerate(paths, start=1):
        p = Path(path).expanduser()
        name = p.name

        if output_callback:
            output_callback(f"[{index}/{total}] Installing {name}…")

        absolute_key = str(Path(p).expanduser().absolute())
        reviewed = (reviewed_fields_by_path or {}).get(absolute_key)
        was_installed = flatpakref_installed(p, user_install, reviewed)

        success, message = install_flatpak_ref_file(
            str(p),
            user_install,
            output_callback,
            delete_source,
            reviewed_fields=reviewed,
            staged=(staged_by_path or {}).get(absolute_key),
        )

        if success:
            success_count += 1
            if was_installed:
                already_installed.append(name)
                result = "ALREADY INSTALLED"
            else:
                installed.append(name)
                result = "INSTALLED"
            if delete_source and message:
                for line in message.splitlines():
                    if (
                        "Moved installation file to Trash" in line
                        or "Could not move installation file to Trash" in line
                    ):
                        source_file_results.append(f"{name}: {line}")
                        break
        else:
            first_line = (message or "").splitlines()[0] if message else "Installation failed"
            failures.append(f"{name}: {first_line}")
            result = "FAILED"

        if output_callback:
            output_callback(f"[{index}/{total}] {result} {name}")

    summary = _format_flatpak_batch_summary(installed, already_installed, failures)

    if source_file_results:
        summary += "\n\nSource file cleanup:\n" + "\n".join(source_file_results[:20])

    return not failures, summary, success_count
# ------------------------------------------------------------
# Single non-APT removal
# ------------------------------------------------------------

def execute_removal(app, cancel=None):
    """
    Used mostly for AppImage removal and some non-batch cases.

    ``cancel`` is checked before each file is unlinked; a stopped removal
    reports the files it already removed instead of claiming success.
    """

    def cancelled():
        return cancel is not None and cancel.is_set()

    key = app_key(app)
    manager = getattr(app, "manager", "")
    package_id = getattr(app, "package_id", "")

    if is_blocked(app):
        message = "Blocked by safety policy."
        _log_action(f"REMOVE_BLOCKED {key} manager={manager} reason=blocked")
        return False, message

    if not can_remove(app):
        message = "Removal is not enabled for this package type yet."
        _log_action(f"REMOVE_SKIPPED {key} manager={manager} reason=not-enabled")
        return False, message

    if not package_id:
        message = "Package ID is missing."
        _log_action(f"REMOVE_FAILED {key} manager={manager} reason=missing-package-id")
        return False, message

    # ------------------------------------------------------------
    # AppImage removal
    # ------------------------------------------------------------
    if manager == "AppImage":
        raw_removal_paths = getattr(app, "removal_paths", None)
        if raw_removal_paths:
            if isinstance(raw_removal_paths, str):
                removal_paths = raw_removal_paths.splitlines()
            else:
                removal_paths = list(raw_removal_paths)
            managed_image_roots = [appimage_dir(), legacy_appimage_dir()]
            applications_root = Path.home() / ".local/share/applications"
            allowed_roots = [*managed_image_roots, applications_root]
            resolved_roots = _resolve_allowed_roots(allowed_roots)
            validated_paths = []
            for raw_path in removal_paths:
                try:
                    lexical_str = _validate_removal_file(
                        raw_path, allowed_roots, resolved_roots
                    )
                except OSError:
                    message = f"Refusing to remove an invalid AppImage installation file: {raw_path}"
                    _log_action(f"REMOVE_BLOCKED {key} manager=AppImage reason=invalid-managed-path")
                    return False, message
                path = Path(lexical_str)
                if path.parent == applications_root and (
                    not path.name.startswith("app-manager-appimage-")
                    or path.suffix != ".desktop"
                ):
                    message = f"Refusing to remove an unowned desktop entry: {raw_path}"
                    _log_action(f"REMOVE_BLOCKED {key} manager=AppImage reason=unowned-desktop-file")
                    return False, message
                validated_paths.append(path)

            desktop_files = [
                path for path in validated_paths
                if path.parent == applications_root
            ]
            if len(desktop_files) != 1:
                message = "The integrated AppImage launcher is missing or ambiguous."
                _log_action(f"REMOVE_BLOCKED {key} manager=AppImage reason=invalid-desktop-count")
                return False, message
            try:
                desktop_content = desktop_files[0].read_text(encoding="utf-8")
            except OSError as error:
                return False, f"Could not verify the AppImage launcher: {error}"
            desktop_keys = _desktop_key_values(desktop_content)
            if (
                desktop_keys.get("x-appmanager-installed-appimage") != "true"
                or desktop_keys.get("x-appmanager-appimage-path") != str(package_id)
            ):
                message = "The launcher does not identify this as an Appector installation."
                _log_action(f"REMOVE_BLOCKED {key} manager=AppImage reason=unverified-desktop")
                return False, message

            if not any(
                path.parent in managed_image_roots and path == Path(package_id)
                for path in validated_paths
            ):
                message = "The installed AppImage copy was not included in its removal record."
                _log_action(f"REMOVE_BLOCKED {key} manager=AppImage reason=missing-installed-image")
                return False, message

            removed = []
            try:
                for path in validated_paths:
                    if cancelled():
                        message = (
                            "Cancelled before every file was removed.\n\n"
                            "Removed files:\n" + "\n".join(removed)
                            if removed
                            else "Cancelled."
                        )
                        _log_action(
                            f"REMOVE_CANCELLED {key} manager=AppImage "
                            f"removed={len(removed)}"
                        )
                        return False, message
                    path.unlink()
                    removed.append(str(path))
            except OSError as error:
                message = (
                    f"Could not remove the integrated AppImage: {error}\n\n"
                    "Removed files:\n" + "\n".join(removed)
                )
                _log_action(f"REMOVE_FAILED {key} manager=AppImage error={error}")
                return False, message

            message = "Removed AppImage launcher and installed copy:\n" + "\n".join(removed)
            _log_action(f"REMOVE_SUCCESS {key} manager=AppImage integrated=true")
            return True, message

        # S8: a standalone AppImage is still a file deletion, so it gets
        # the same allowlist/ownership/regular-file validation as managed
        # removals instead of unlinking package_id unchecked.
        allowed_roots = [
            Path.home() / "Applications",
            Path.home() / "Downloads",
            Path("/opt"),
            Path("/usr/local/bin"),
        ]
        resolved_roots = _resolve_allowed_roots(allowed_roots)
        try:
            lexical = _validate_removal_file(package_id, allowed_roots, resolved_roots)
        except OSError as error:
            _log_action(
                f"REMOVE_BLOCKED {key} manager=AppImage reason=invalid-path"
            )
            return False, str(error)

        path = Path(lexical)

        if not path.is_file():
            message = "AppImage file not found."
            _log_action(f"REMOVE_FAILED {key} manager=AppImage reason=file-not-found")
            return False, message

        if cancelled():
            _log_action(f"REMOVE_CANCELLED {key} manager=AppImage removed=0")
            return False, "Cancelled."

        cmd_preview = f"rm {shlex.quote(str(path))}"
        _log_action(f"REMOVE_START {key} manager=AppImage cmd={cmd_preview}")

        try:
            path.unlink()
            message = f"Deleted:\n{path}"
            _log_action(f"REMOVE_SUCCESS {key} manager=AppImage")
            return True, message
        except OSError as e:
            message = str(e)
            _log_action(f"REMOVE_FAILED {key} manager=AppImage error={message}")
            return False, message

    if manager == "Flatpak":
        # Fresh-eyes review: the single-item path now actually invokes
        # flatpak, so it needs the same reference validation as the batch
        # path instead of trusting the scanner's package_id.
        if not _is_safe_package_id(package_id):
            _log_action(
                f"REMOVE_BLOCKED {key} manager=Flatpak reason=unsafe-package-id"
            )
            return False, "Unsafe or invalid Flatpak package ID."
        if cancelled():
            _log_action(f"REMOVE_CANCELLED {key} manager=Flatpak removed=0")
            return False, "Cancelled."
        installation = str(getattr(app, "installation", "") or "").strip()
        if installation.lower() in {"", "user"}:
            executable = shutil.which("flatpak")
            if not executable:
                return False, "flatpak command not found."
            _log_action(f"REMOVE_START {key} manager=Flatpak scope=user")
            try:
                returncode, output = _run_command_raw(
                    [executable, "uninstall", "-y", "--user", "--", package_id],
                    timeout=300,
                    cancel=cancel,
                )
            except OSError as error:
                _log_action(f"REMOVE_FAILED {key} manager=Flatpak error={error}")
                return False, str(error)
            if returncode == 130 and "Command was cancelled." in output:
                _log_action(f"REMOVE_CANCELLED {key} manager=Flatpak")
                return False, "Cancelled."
            if returncode == 0:
                _log_action(f"REMOVE_SUCCESS {key} manager=Flatpak scope=user")
                # ASYNC-1: the result a dialog shows is a sentence, never
                # the command's stdout; the raw run stays in the action log.
                return True, "Removed."
            _log_action(f"REMOVE_FAILED {key} manager=Flatpak")
            return False, describe_exit(returncode, output, "Flatpak removal")

        # A system installation is removed through the named helper action,
        # which re-validates the reference as root.
        try:
            result = helper_client.remove_flatpak_system(
                [package_id],
                installation=installation,
                output_callback=None,
                cancel=cancel,
            )
        except HelperUnavailable as error:
            return False, str(error)
        except OSError as error:
            return False, f"Could not start the privileged helper: {error}"
        if getattr(result, "cancelled", False):
            _log_action(f"REMOVE_CANCELLED {key} manager=Flatpak scope=system")
            return False, result.message or "Cancelled."
        if result.ok:
            _log_action(f"REMOVE_SUCCESS {key} manager=Flatpak scope=system")
            return True, result.message or "Removed."
        _log_action(f"REMOVE_FAILED {key} manager=Flatpak scope=system")
        return False, result.message or "Flatpak removal failed."

    if manager == "Manual":
        paths = _manual_removal_paths(app)
        if not paths:
            message = "No safe launcher or executable files were detected."
            _log_action(f"REMOVE_FAILED {key} manager=Manual reason=no-safe-paths")
            return False, message

        allowed_roots = [
            Path.home() / ".local/share/applications",
            Path("/usr/local/share/applications"),
            Path.home() / ".local/bin",
            Path.home() / ".cargo/bin",
            Path.home() / "go/bin",
            Path.home() / ".npm-global/bin",
            # Retained so launchers created by older versions in this
            # developer-specific directory can still be removed.
            Path.home() / ".opencode/bin",
            Path.home() / "bin",
            Path.home() / "Applications",
            Path("/usr/local/bin"),
            Path("/opt"),
        ]
        resolved_roots = _resolve_allowed_roots(allowed_roots)
        validated_paths = []
        for value in paths:
            try:
                validated_paths.append(
                    _validate_removal_file(value, allowed_roots, resolved_roots)
                )
            except OSError as error:
                message = str(error)
                reason = (
                    "outside-allowed-path"
                    if "outside known manual-install" in message
                    else "invalid-path"
                )
                _log_action(f"REMOVE_FAILED {key} manager=Manual reason={reason} path={value}")
                if reason == "outside-allowed-path":
                    _log_action(f"REMOVE_BLOCKED {key} manager=Manual reason=outside-allowed-path")
                return False, message

        requires_privilege = any(
            not os.access(str(Path(path).parent), os.W_OK)
            for path in validated_paths
        )
        if requires_privilege:
            message = (
                "Appector refuses to remove manual app files that require "
                "administrator privileges. Remove this app with its package "
                "manager or another reviewed system-administration method."
            )
            _log_action(f"REMOVE_BLOCKED {key} manager=Manual reason=privileged-path")
            return False, message
        else:
            removed = []
            failures = []
            for value in validated_paths:
                if cancelled():
                    if not removed and not failures:
                        message = "Cancelled."
                    else:
                        sections = [
                            "Cancelled before every file was removed."
                        ]
                        if removed:
                            sections.append("Removed:\n" + "\n".join(removed))
                        if failures:
                            sections.append("Failed:\n" + "\n".join(failures))
                        message = "\n\n".join(sections)
                    _log_action(
                        f"REMOVE_CANCELLED {key} manager=Manual "
                        f"removed={len(removed)}"
                    )
                    return False, message
                try:
                    Path(value).unlink()
                    removed.append(value)
                except OSError as error:
                    failures.append(f"{value}: {error}")

            if failures:
                message = "Some manual app files could not be removed:\n" + "\n".join(failures)
                if removed:
                    message += "\n\nRemoved:\n" + "\n".join(removed)
                _log_action(f"REMOVE_FAILED {key} manager=Manual error={message}")
                return False, message

        message = "Removed manual app files:\n" + "\n".join(validated_paths)
        _log_action(f"REMOVE_SUCCESS {key} manager=Manual")
        return True, message

    message = "Use batch removal for this package type."
    _log_action(f"REMOVE_SKIPPED {key} manager={manager} reason=use-batch")
    return False, message


def _desktop_key_values(content: str):
    """Parse a .desktop file into its [Desktop Entry] key/value pairs (S8).

    Exact per-line parsing instead of substring search, so a launcher for
    ``x.AppImage`` can no longer satisfy a check for ``x.AppImage.bak``.
    """
    keys = {}
    in_entry = False
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            in_entry = line.lower() == "[desktop entry]"
            continue
        if not in_entry or "=" not in line:
            continue
        name, _, value = line.partition("=")
        keys.setdefault(name.strip().lower(), value.strip())
    return keys


def _manual_removal_paths(app):
    raw_paths = getattr(app, "removal_paths", None)
    if isinstance(raw_paths, str):
        paths = raw_paths.splitlines()
    elif raw_paths:
        paths = list(raw_paths)
    else:
        paths = [getattr(app, "package_id", "")]

    return list(dict.fromkeys(
        str(Path(path).expanduser())
        for path in paths
        if str(path or "").strip()
    ))


def _resolve_allowed_roots(roots):
    """Resolve allowed roots once so parent-symlink escapes are detected."""
    resolved = []
    for root in roots:
        try:
            resolved.append(Path(root).expanduser().resolve())
        except OSError:
            resolved.append(Path(os.path.abspath(Path(root).expanduser())))
    return resolved


def _validate_removal_file(value, allowed_roots, resolved_roots):
    """Validate one manual/AppImage file before it is unlinked.

    A path shape check proves well-formedness, not authorization, so this
    requires all three properties of a destructive-path target:

    1. **Allowlisted root** - the symlink-resolved path sits under one of the
       allowed roots, and is at least one level below it (so the root itself
       can never be the deletion target).
    2. **Ownership evidence** - the target is owned by the current user. This
       mirrors the kernel's sticky-directory rule and stops Appector from
       deleting files it does not own.
    3. **Regular file or symlink** - directories, FIFOs, sockets and devices are
       refused outright.

    Returns the lexical absolute path string. Symlinks are permitted because
    unlinking removes only the link; their resolved target is never followed.
    """
    lexical = Path(os.path.abspath(Path(value).expanduser()))
    if not lexical.is_absolute():
        raise OSError(f"Manual app file is not an absolute path: {value}")
    if not any(lexical.is_relative_to(root) for root in allowed_roots):
        raise OSError(
            f"Refusing to remove a file outside known manual-install locations: {value}"
        )

    try:
        file_stat = lexical.lstat()
    except FileNotFoundError:
        raise OSError(
            f"Manual app file no longer exists or is not a regular file: {value}"
        ) from None

    is_symlink = stat.S_ISLNK(file_stat.st_mode)
    if not is_symlink and not stat.S_ISREG(file_stat.st_mode):
        raise OSError(
            f"Refusing to remove a file that is not a regular file: {value}"
        )

    # Ownership evidence, read before the deletion decision. Root-owned files
    # in user-writable directories (sticky dirs, world-writable roots) are
    # never ours to remove.
    current_uid = os.getuid() if hasattr(os, "getuid") else None
    if current_uid is not None and file_stat.st_uid != current_uid:
        raise OSError(
            f"Refusing to remove a file that is not owned by the current user: "
            f"{value}"
        )

    # Symlinks are deleted by unlinking the link itself, but the parent
    # chain may still be redirected out of the allowlist (S8): resolve the
    # parent directory and require it to sit inside an allowed root, the
    # same rule non-symlink targets follow.
    if is_symlink:
        try:
            resolved_parent = lexical.parent.resolve()
        except (OSError, RuntimeError) as error:
            raise OSError(
                f"Could not resolve manual app file {value}: {error}"
            ) from error
        for root in resolved_roots:
            if resolved_parent == root or resolved_parent.is_relative_to(root):
                return str(lexical)
        raise OSError(
            f"Refusing to remove a file outside known manual-install locations: {value}"
        )

    try:
        resolved = lexical.resolve()
    except (OSError, RuntimeError) as error:
        raise OSError(
            f"Could not resolve manual app file {value}: {error}"
        ) from error

    for root in resolved_roots:
        if not resolved.is_relative_to(root):
            continue
        # At least one level below the root, so the root can never be the
        # deletion target itself.
        if len(resolved.relative_to(root).parts) < 1:
            raise OSError(
                f"Refusing to remove an allowed root itself: {value}"
            )
        return str(lexical)

    raise OSError(
        f"Refusing to remove a file outside known manual-install locations: {value}"
    )


# ------------------------------------------------------------
# APT simulation helpers
# ------------------------------------------------------------

def simulate_apt_remove_multiple(package_ids, purge=False):
    """
    Runs:
        apt-get --simulate remove pkg1 pkg2 ...
    or:
        apt-get --simulate purge pkg1 pkg2 ...
    """
    if not package_ids:
        return True, "", []

    apt_get_command = shutil.which("apt-get") or "/usr/bin/apt-get"
    apt_action = "purge" if purge else "remove"

    cmd = [
        apt_get_command,
        "-s",
        apt_action,
        "--",
        *list(package_ids),
    ]

    _log_action(f"APT_SIMULATION cmd={shlex.join(cmd)}")

    returncode, output = _run_command_raw(
        cmd,
        env_overrides={"LC_ALL": "C"},
    )

    if returncode != 0:
        _log_action("APT_SIMULATION_FAILED")
        return False, output, []

    removed_packages = _parse_apt_simulation_removed_packages(output)

    _log_action(f"APT_SIMULATION_SUCCESS removed_count={len(removed_packages)}")

    return True, output, removed_packages


# ------------------------------------------------------------
# Single APT removal
# ------------------------------------------------------------

def prepare_apt_removal(app, purge=False):
    """Preview an APT removal and return the binding plan (S4).

    Returns (success, message, plan, warnings); the plan must be handed to
    execute_apt_removal, which refuses to run without it or when the
    re-simulation no longer matches.
    """
    manager = getattr(app, "manager", "")
    package_id = getattr(app, "package_id", "")

    if manager != "APT":
        return False, "This is not an APT package.", None, ""
    if not can_remove_single(app):
        return False, "This APT package is blocked by safety policy.", None, ""
    if not package_id:
        return False, "APT package ID is missing.", None, ""

    success, output, removed_packages = simulate_apt_remove_multiple([package_id], purge=purge)

    if not success:
        # ASYNC-1: the single-app preview shows the mapped sentence —
        # lock wording, apt's E: line — never raw simulation output.
        message = describe_exit(None, output, "APT simulation")
        return False, message, None, ""

    removed_base_names = {_base_package_name(p) for p in removed_packages}
    target_name = _base_package_name(package_id)

    if target_name not in removed_base_names:
        # ASYNC-1: the simulation *succeeded*, so there is no exit code to
        # map and the curated explanation is the whole message. Pasting the
        # plan the successful `apt -s` printed would put a bulk dump in a
        # dialog; the confirmed plan is shown separately when it confirms.
        message = (
            f"APT simulation did not confirm removal of '{package_id}'.\n\n"
            "It may already be removed, held, or not removable by APT."
        )
        return False, message, None, ""

    critical_removed = [
        p
        for p in removed_packages
        if is_critical_apt_package_name(p)
    ]

    if critical_removed:
        message = (
            "Blocked by safety policy.\n\n"
            "APT simulation says the following critical packages would be removed:\n\n"
            f"{_format_package_list(critical_removed)}\n\n"
            "This operation will not be allowed from this app."
        )
        return False, message, None, ""

    warnings = []

    # One-shot override: a cascade over the cap no longer dead-ends the
    # preview. This sentence travels in the confirm dialog's Warnings
    # section, whose destructive "Remove anyway" button is the only
    # control that may call Plan.allow_over_cap — the plan built below
    # stays clean until then, so every gate refuses an over-cap run that
    # somehow skipped that dialog.
    if len(removed_packages) > APT_MAX_REMOVALS:
        warnings.append(over_cap_warning(len(removed_packages)))

    if len(removed_packages) > 1:
        warnings.append(
            f"This will also remove {len(removed_packages) - 1} related package(s)."
        )

    if len(removed_packages) > 20:
        warnings.append(
            "A relatively large number of packages will be removed."
        )

    message = (
        "APT simulation preview:\n\n"
        "The following packages will be removed:\n\n"
        f"{_format_package_list(removed_packages)}\n\n"
        f"Total packages to remove: {len(removed_packages)}\n\n"
        f"{get_removal_size_estimate([], apt_package_ids=removed_packages)}"
    )

    plan = Plan(
        action="purge" if purge else "remove",
        package_ids=[package_id],
        removed_preview=list(removed_packages),
        text=message,
    )
    return True, message, plan, "\n".join(warnings)


def execute_apt_removal(app, purge=False, plan=None, cancel=None):
    """Execute an APT removal that the user confirmed via `prepare_apt_removal`.

    S4: the confirmed :class:`Plan` is mandatory. The removal is re-simulated
    and refused when the transaction grew or no longer matches the preview.
    """
    key = app_key(app)
    manager = getattr(app, "manager", "")
    package_id = getattr(app, "package_id", "")

    if manager != "APT":
        return False, "This is not an APT package."

    if not can_remove_single(app):
        message = "Blocked by safety policy."
        _log_action(f"APT_REMOVE_BLOCKED {key} reason=blocked")
        return False, message

    if not package_id:
        message = "APT package ID is missing."
        _log_action(f"APT_REMOVE_FAILED {key} reason=missing-package-id")
        return False, message

    sim_success, sim_output, removed_packages = simulate_apt_remove_multiple([package_id], purge=purge)

    if not sim_success:
        _log_action(f"APT_REMOVE_FAILED {key} reason=simulation-failed")
        # ASYNC-1: mapped sentence (lock wording, quoted E: line); the raw
        # simulation output is already in the action log.
        return False, describe_exit(None, sim_output, "APT simulation")

    plan_ok, plan_message = check_apt_removal_plan(
        plan, [package_id], removed_packages
    )
    if not plan_ok:
        _log_action(f"APT_REMOVE_BLOCKED {key} reason=plan-mismatch")
        return False, plan_message

    # UX-1: do not authenticate a removal that is already known to fail on
    # the lock; the probe is advisory and the helper still re-checks.
    busy = running_package_manager()
    if busy:
        _log_action(f"APT_REMOVE_BLOCKED {key} reason=package-manager-busy")
        return False, apt_lock_busy_message(busy)

    # S6: the removal runs through the privileged helper, which
    # re-validates the plan and the policy as root. A purge's conffile
    # backup is made there too, as root (S9).
    _log_action(
        f"APT_REMOVE_START {key} helper=remove-apt purge={purge}"
        + (" over_cap=1" if plan is not None and plan.cap_override else "")
    )

    try:
        result = helper_client.remove_apt(
            [package_id],
            plan=plan,
            purge=purge,
            output_callback=None,
            cancel=cancel,
        )
    except HelperUnavailable as error:
        return False, f"{error}"
    except OSError as error:
        return False, f"Could not start the privileged helper: {error}"

    success = result.ok
    message = result.message or ("Removed." if success else "Removal failed.")
    backup_note = ""
    for event in result.events:
        if event.get("type") == "backup":
            backup_note = _purge_backup_note(
                event.get("path"), int(event.get("files", 0) or 0)
            )

    if success:
        _log_action(f"APT_REMOVE_SUCCESS {key}")
        if backup_note:
            message = f"{message}\n\n{backup_note}"
    else:
        if is_apt_lock_busy(message):
            message = apt_lock_busy_message("the dpkg lock was held")
        _log_action(f"APT_REMOVE_FAILED {key} error={message}")
        if backup_note:
            message = f"{message}\n\n{backup_note}"

    return success, message

def prepare_apt_batch_preview(apps, purge=False):
    """
    Prepares a preview for batch APT removal.

    Returns a dictionary:

        has_apt:
            True if APT apps were included

        apt_ok:
            True if APT batch simulation passed safety checks

        preview:
            human-readable APT simulation preview

        blocked:
            list of (app_name, reason)

        blocked_keys:
            set of app_key values that should be excluded from removal

        removed_packages:
            packages APT says will be removed

        warnings:
            list of warning strings

        over_cap:
            True when the APT cascade exceeds APT_MAX_REMOVALS — the
            batch is not blocked, but the confirm dialog must obtain the
            one-shot "Remove anyway" consent (the plan carries
            ``cap_override``)
    """

    apts = [
        app
        for app in apps
        if getattr(app, "manager", "") == "APT"
    ]

    preview = {
        "has_apt": bool(apts),
        "apt_ok": True,
        "preview": "",
        "blocked": [],
        "blocked_keys": set(),
        "removed_packages": [],
        "warnings": [],
        # The cascade exceeded APT_MAX_REMOVALS: nothing is blocked, but
        # the confirm dialog must say so and ask "Remove anyway".
        "over_cap": False,
        # S4: the plan binds the confirmed simulation to the execution.
        "plan": None,
    }

    if not apts:
        return preview

    apt_ids = []
    valid_apps = []

    for app in apts:
        name = getattr(app, "name", "") or getattr(app, "package_id", "") or "Unknown"
        package_id = getattr(app, "package_id", "") or ""

        if is_blocked(app):
            preview["blocked"].append((name, "Blocked by safety policy."))
            preview["blocked_keys"].add(app_key(app))
            continue

        if not _is_safe_package_id(package_id):
            preview["blocked"].append((name, "Unsafe or invalid APT package ID."))
            preview["blocked_keys"].add(app_key(app))
            continue

        apt_ids.append(package_id)
        valid_apps.append(app)

    if not apt_ids:
        preview["apt_ok"] = False
        return preview

    success, output, removed_packages = simulate_apt_remove_multiple(apt_ids, purge=purge)

    preview["removed_packages"] = removed_packages

    if not success:
        preview["apt_ok"] = False
        # ASYNC-1: the blocked-removal dialog shows the mapped sentence —
        # lock wording, apt's own E: line — never raw simulation output.
        preview["preview"] = describe_exit(None, output, "APT simulation")

        for app in valid_apps:
            preview["blocked"].append(
                (
                    getattr(app, "name", "Unknown"),
                    "APT simulation failed.",
                )
            )
            preview["blocked_keys"].add(app_key(app))

        return preview

    removed_base_names = {
        _base_package_name(package_name)
        for package_name in removed_packages
    }

    missing = [
        package_id
        for package_id in apt_ids
        if _base_package_name(package_id) not in removed_base_names
    ]

    if missing:
        preview["apt_ok"] = False

        # ASYNC-1: the same rule as the single-app preview — the curated
        # header plus the package list is the message. The successful
        # `apt -s` plan behind it is a bulk dump and stays out of the
        # dialog (it is logged with the simulation command).
        preview["preview"] = (
            "APT simulation did not confirm removal for:\n\n"
            f"{_format_package_list(missing)}"
        )

        for app in valid_apps:
            preview["blocked"].append(
                (
                    getattr(app, "name", "Unknown"),
                    "Not confirmed by APT simulation.",
                )
            )
            preview["blocked_keys"].add(app_key(app))

        return preview

    critical_removed = [
        package_name
        for package_name in removed_packages
        if is_critical_apt_package_name(package_name)
    ]

    if critical_removed:
        preview["apt_ok"] = False

        preview["preview"] = (
            "Blocked by safety policy.\n\n"
            "APT simulation says the following critical packages would be removed:\n\n"
            f"{_format_package_list(critical_removed)}"
        )

        for app in valid_apps:
            preview["blocked"].append(
                (
                    getattr(app, "name", "Unknown"),
                    "Simulation would remove critical packages.",
                )
            )
            preview["blocked_keys"].add(app_key(app))

        return preview

    # One-shot override: a cascade over APT_MAX_REMOVALS — whether the
    # user marked that many apps or the dependency graph grew — is no
    # longer a dead end. The preview survives with a warning; only the
    # confirm dialog's "Remove anyway" binds the consent, and the root
    # side lifts its request ceiling to the plan cap for exactly that one
    # transaction (see the request parsing in helper.py). Critical names
    # were refused above and stay refused at execution.
    if len(removed_packages) > APT_MAX_REMOVALS:
        preview["over_cap"] = True
        preview["warnings"].append(
            over_cap_warning(len(removed_packages))
        )

    # Only a simulation that survived every check may become a plan: a
    # blocked batch must not carry an executable plan it could run later.
    # P1-A: the batch plan names the operation it confirmed — "batch-purge"
    # for a purge batch, "batch-remove" otherwise — so the root side can
    # bind the purge flag to the confirmed plan instead of trusting a
    # permissive set of removal-ish action names.
    # An over-cap cascade is still a clean plan here: the confirm
    # dialog's "Remove anyway" is what calls allow_over_cap, so consent
    # is bound at the press, not at the preview.
    preview["plan"] = Plan(
        action="batch-purge" if purge else "batch-remove",
        package_ids=list(apt_ids),
        removed_preview=list(removed_packages),
    )

    selected_packages = sorted(
        {
            _base_package_name(package_id)
            for package_id in apt_ids
        }
    )

    selected_base_names = set(selected_packages)

    extra_packages = sorted(
        [
            package_name
            for package_name in removed_packages
            if _base_package_name(package_name) not in selected_base_names
        ]
    )

    lines = []

    lines.append("Selected APT packages:")
    lines.append("")
    lines.append(_format_package_list(selected_packages))

    if extra_packages:
        lines.append("")
        lines.append("Additional packages that will also be removed:")
        lines.append("")
        lines.append(_format_package_list(extra_packages))

    lines.append("")
    lines.append(f"Total packages to remove: {len(removed_packages)}")

    preview["preview"] = "\n".join(lines)

    if extra_packages:
        preview["warnings"].append(
            f"This will also remove {len(extra_packages)} additional package(s)."
        )

    if len(removed_packages) > 20:
        preview["warnings"].append(
            "A relatively large number of packages will be removed."
        )

    return preview

# ------------------------------------------------------------
# Batch removal
# ------------------------------------------------------------

def _per_package_results(result):
    """Per-package outcomes the helper emitted, if any.

    An installed helper that predates per-package events reports only the
    group outcome; callers then fall back to it for every app, which is
    the old all-or-nothing labelling.
    """
    outcomes = {}
    for event in getattr(result, "events", None) or ():
        if event.get("type") != "package":
            continue
        package = event.get("package")
        if isinstance(package, str):
            outcomes[package] = (
                bool(event.get("ok")),
                str(event.get("message") or ""),
            )
    return outcomes


def execute_batch_removal(apps, progress_callback=None, purge=False, apt_plan=None,
                          cancel=None, output_callback=None):

    """
    Batch removal designed to reduce repeated privilege prompts.

    AppImage:
        removed individually, no privilege needed

    User Flatpak:
        grouped in one non-privileged script

    Snap/system Flatpak/APT:
        grouped into one privileged shell script where possible

    ``output_callback`` receives each streamed line of the privileged runs
    as it happens — every other long-running flow passes one, and without
    it the batch dialog sits silent for the whole transaction.

    Returns:

        results:
            list of (app, success, message)

        summary:
            short summary string
    """

    apps = list(apps)

    results_by_key = {}

    def cancel_requested():
        return cancel is not None and cancel.is_set()

    def mark_not_started(app):
        results_by_key[result_key(app)] = (False, NOT_STARTED_MESSAGE)

    def result_key(app):
        """F-02: one result per installation, not only per package ID."""
        installation = str(getattr(app, "installation", "") or "").strip()
        return (app_key(app), installation)

    manual_apps = []
    appimages = []
    snaps = []
    user_flatpaks = []
    system_flatpaks = []
    apts = []

    for app in apps:
        manager = getattr(app, "manager", "")

        if manager == "Manual":
            manual_apps.append(app)
        elif manager == "AppImage":
            appimages.append(app)
        elif manager == "Snap":
            snaps.append(app)
        elif manager == "Flatpak":
            # F11: the scanner records the installation name explicitly;
            # falling back to the old "system" substring check keeps old
            # entries working.
            installation = str(getattr(app, "installation", "") or "").strip().lower()
            details = str(getattr(app, "details", "") or "").lower()
            if installation:
                is_system = installation not in {"user", ""}
            else:
                is_system = "system" in details
            if is_system:
                system_flatpaks.append(app)
            else:
                user_flatpaks.append(app)
        elif manager == "APT":
            apts.append(app)

    # F16: the step total is tracked dynamically so blocked groups can
    # neither stall the bar below 100% nor double-count a group that never
    # runs (every APT item blocked, for example).
    progress_state = {"current": 0, "total": 0}

    def report(message, reserve=False):
        if reserve:
            progress_state["total"] += 1
        else:
            progress_state["current"] += 1
            if progress_state["current"] > progress_state["total"]:
                progress_state["total"] = progress_state["current"]
        if progress_callback:
            progress_callback(
                progress_state["current"],
                progress_state["total"],
                message,
            )

    for app in manual_apps:
        if cancel_requested():
            mark_not_started(app)
            continue
        name = getattr(app, "name", "Manual app")
        report(f"Removing {name}…")
        success, message = execute_removal(app)
        results_by_key[result_key(app)] = (success, message)

    # ------------------------------------------------------------
    # AppImage removals
    # ------------------------------------------------------------
    for app in appimages:
        if cancel_requested():
            mark_not_started(app)
            continue
        name = getattr(app, "name", "AppImage")
        report(f"Removing {name}…")

        success, message = execute_removal(app)
        results_by_key[result_key(app)] = (success, message)

    # ------------------------------------------------------------
    # User Flatpak removals (no privilege, one command per app)
    # ------------------------------------------------------------
    if user_flatpaks:
        report(f"Removing {len(user_flatpaks)} Flatpak app(s)…")

        for app in user_flatpaks:
            if cancel_requested():
                mark_not_started(app)
                continue
            package_id = getattr(app, "package_id", "") or ""
            # F-01: mirror the system branch's safety gate. The user-scope
            # branch previously trusted the preview entirely.
            if is_blocked(app):
                results_by_key[result_key(app)] = (
                    False,
                    "Blocked by safety policy.",
                )
                continue
            if not _is_safe_package_id(package_id):
                results_by_key[result_key(app)] = (
                    False,
                    "Unsafe or invalid Flatpak package ID.",
                )
                continue
            installation = str(getattr(app, "installation", "") or "").strip().lower()
            scope = ["--user"] if installation in {"user", ""} else [
                f"--installation={installation}"
            ]
            cmd = [
                shutil.which("flatpak") or "flatpak",
                "uninstall",
                "-y",
                *scope,
                "--",
                package_id,
            ]
            returncode, output = _run_command_raw(cmd, timeout=300)
            success = returncode == 0
            # ASYNC-1: one sentence per result — curated on success and
            # mapped from the exit code on failure, never the raw stream.
            results_by_key[result_key(app)] = (
                success,
                "Removed."
                if success
                else describe_exit(returncode, output, "Flatpak removal"),
            )

    # ------------------------------------------------------------
    # APT validation/simulation
    # ------------------------------------------------------------
    apt_valid_apps = []
    apt_ids = []

    if apts and cancel_requested():
        for app in apts:
            mark_not_started(app)
        apts = []

    if apts:
        report("Checking APT dependencies…", reserve=True)

        for app in apts:
            package_id = getattr(app, "package_id", "") or ""

            if is_blocked(app):
                results_by_key[result_key(app)] = (
                    False,
                    "Blocked by safety policy.",
                )
                continue

            if not _is_safe_package_id(package_id):
                results_by_key[result_key(app)] = (
                    False,
                    "Unsafe or invalid APT package ID.",
                )
                continue

            apt_valid_apps.append(app)
            apt_ids.append(package_id)

        if apt_ids:
            sim_success, sim_output, removed_packages = simulate_apt_remove_multiple(apt_ids, purge=purge)

            if not sim_success:
                # ASYNC-1: the whole APT group gets the same mapped
                # sentence; the raw simulation output stays in the log.
                message = describe_exit(None, sim_output, "APT simulation")
                for app in apt_valid_apps:
                    results_by_key[result_key(app)] = (False, message)

                apt_valid_apps = []
                apt_ids = []
            else:
                # S4: consent is bound to the confirmed plan; a re-simulation
                # that grew (or a missing plan) blocks only the APT group.
                plan_ok, plan_message = check_apt_removal_plan(
                    apt_plan, apt_ids, removed_packages
                )

                if not plan_ok:
                    for app in apt_valid_apps:
                        results_by_key[result_key(app)] = (False, plan_message)

                    apt_valid_apps = []
                    apt_ids = []

    # ------------------------------------------------------------
    # Privileged grouped removal:
    # Snap + system Flatpak + APT
    # ------------------------------------------------------------
    snap_ids = []
    system_flatpak_ids = []
    privileged_apps = []
    privileged_expected = []

    snap_exe = shutil.which("snap") if snaps else None
    flatpak_exe = shutil.which("flatpak") if system_flatpaks else None
    apt_get_exe = shutil.which("apt-get") if apt_valid_apps else None

    if snaps and not snap_exe:
        for app in snaps:
            results_by_key[result_key(app)] = (
                False,
                "snap command not found.",
            )

    if snaps and snap_exe:
        for app in snaps:
            package_id = getattr(app, "package_id", "") or ""

            if not _is_safe_package_id(package_id):
                results_by_key[result_key(app)] = (
                    False,
                    "Unsafe or invalid Snap package ID.",
                )
                continue

            if is_blocked(app):
                results_by_key[result_key(app)] = (
                    False,
                    "Blocked by safety policy.",
                )
                continue

            snap_ids.append(package_id)
            privileged_apps.append(app)
            privileged_expected.append(("Snap", package_id))

    if system_flatpaks and not flatpak_exe:
        for app in system_flatpaks:
            results_by_key[result_key(app)] = (
                False,
                "flatpak command not found.",
            )

    if system_flatpaks and flatpak_exe:
        for app in system_flatpaks:
            package_id = getattr(app, "package_id", "") or ""

            if not _is_safe_package_id(package_id):
                results_by_key[result_key(app)] = (
                    False,
                    "Unsafe or invalid Flatpak package ID.",
                )
                continue

            if is_blocked(app):
                results_by_key[result_key(app)] = (
                    False,
                    "Blocked by safety policy.",
                )
                continue

            system_flatpak_ids.append(package_id)
            privileged_apps.append(app)
            privileged_expected.append(("Flatpak", package_id))

    if apt_valid_apps and not apt_get_exe:
        for app in apt_valid_apps:
            results_by_key[result_key(app)] = (
                False,
                "apt-get command not found.",
            )

        apt_valid_apps = []
        apt_ids = []

    if apt_valid_apps and apt_get_exe:
        for app in apt_valid_apps:
            privileged_apps.append(app)
            privileged_expected.append(
                ("APT", getattr(app, "package_id", "") or "")
            )

    if cancel_requested():
        for app in privileged_apps:
            mark_not_started(app)

    if snap_ids or system_flatpak_ids or apt_ids:
        report("Removing apps with administrator privileges…", reserve=True)

        # S9: the conffile backup for a batch purge is made inside the
        # helper (as root), together with the removal, so a root-only
        # conffile can no longer block the purge or split the transaction.

        # S6: the privileged groups run through the dedicated helper,
        # one named action per manager; the pkexec sh -c text protocol is
        # gone. Failures are isolated per group.
        def fail_group(apps, message):
            for app in apps:
                results_by_key[result_key(app)] = (False, message)

        if snap_ids and not cancel_requested():
            try:
                result = helper_client.remove_snap(
                    snap_ids, output_callback=output_callback, cancel=cancel
                )
                snap_message = result.message or (
                    "Removed." if result.ok else "Snap removal failed."
                )
                per_package = _per_package_results(result)
                cancelled = getattr(result, "cancelled", False)
                for app in snaps:
                    if result_key(app) not in results_by_key:
                        own = per_package.get(
                            getattr(app, "package_id", "") or ""
                        )
                        if own is not None:
                            results_by_key[result_key(app)] = own
                        else:
                            results_by_key[result_key(app)] = (
                                False if cancelled else result.ok,
                                CANCELLED_MESSAGE
                                if cancelled
                                else snap_message,
                            )
            except (HelperUnavailable, OSError) as error:
                fail_group(
                    [app for app in snaps if result_key(app) not in results_by_key],
                    str(error),
                )

        if system_flatpak_ids and not cancel_requested():
            # Group by installation: refs live in specific system
            # installations, and collapsing mixed selections onto the
            # default one would uninstall from the wrong place (or fail).
            flatpak_groups = {}
            for app in system_flatpaks:
                if result_key(app) in results_by_key:
                    continue  # already blocked or failed individually
                installation = str(
                    getattr(app, "installation", "") or ""
                ).strip()
                flatpak_groups.setdefault(installation, []).append(app)
            for installation, group_apps in flatpak_groups.items():
                group_ids = [
                    getattr(app, "package_id", "") or "" for app in group_apps
                ]
                try:
                    result = helper_client.remove_flatpak_system(
                        group_ids,
                        installation=installation or None,
                        output_callback=output_callback,
                        cancel=cancel,
                    )
                    flatpak_message = result.message or (
                        "Removed." if result.ok else "Flatpak removal failed."
                    )
                    cancelled = getattr(result, "cancelled", False)
                    per_package = _per_package_results(result)
                    for app in group_apps:
                        own = per_package.get(
                            getattr(app, "package_id", "") or ""
                        )
                        if own is not None:
                            results_by_key[result_key(app)] = own
                        else:
                            results_by_key[result_key(app)] = (
                                False if cancelled else result.ok,
                                CANCELLED_MESSAGE
                                if cancelled
                                else flatpak_message,
                            )
                except (HelperUnavailable, OSError) as error:
                    fail_group(group_apps, str(error))

        busy = running_package_manager() if apt_ids else None
        if apt_ids and cancel_requested():
            fail_group(apt_valid_apps, NOT_STARTED_MESSAGE)
        elif apt_ids and busy:
            fail_group(apt_valid_apps, apt_lock_busy_message(busy))
        elif apt_ids and apt_plan is None:
            # Never fabricate a plan from the live simulation: consent must
            # bind to the preview the user actually confirmed (S4). The
            # gate above usually catches this earlier.
            fail_group(apt_valid_apps, "A confirmed removal plan is required.")
        elif apt_ids and apt_plan.action not in (
            {"batch-purge"} if purge else {"batch-remove"}
        ):
            # P1-A: a plan confirmed for the other operation must not be
            # executed with this purge flag (the helper refuses it too).
            fail_group(
                apt_valid_apps,
                "The confirmed plan does not match the requested "
                "remove/purge operation; preview the removal again.",
            )
        elif apt_ids:
            _log_action(
                f"APT_BATCH_REMOVE_START count={len(apt_ids)}"
                + (" over_cap=1" if apt_plan.cap_override else "")
            )
            try:
                result = helper_client.remove_apt(
                    apt_ids,
                    plan=apt_plan,
                    purge=purge,
                    output_callback=output_callback,
                    cancel=cancel,
                )
                cancelled = getattr(result, "cancelled", False)
                apt_message = result.message or (
                    "Removed." if result.ok else "APT removal failed."
                )
                if not result.ok and is_apt_lock_busy(apt_message):
                    apt_message = apt_lock_busy_message("the dpkg lock was held")
                events_note = ""
                for event in result.events:
                    if event.get("type") == "backup":
                        events_note = _purge_backup_note(
                            event.get("path"), int(event.get("files", 0) or 0)
                        )
                if events_note:
                    apt_message = f"{apt_message}\n\n{events_note}"
                # Per-package outcomes win over the group outcome: one
                # package apt refused must not fail the apps that were
                # removed. A package with no event (an older helper, or a
                # run the user cancelled) keeps the group/cancelled label.
                per_package = _per_package_results(result)
                for app in apt_valid_apps:
                    if result_key(app) in results_by_key:
                        continue
                    own = per_package.get(
                        getattr(app, "package_id", "") or ""
                    )
                    if own is None:
                        results_by_key[result_key(app)] = (
                            False if cancelled else result.ok,
                            CANCELLED_MESSAGE if cancelled else apt_message,
                        )
                        continue
                    own_ok, own_message = own
                    if not own_ok and is_apt_lock_busy(own_message):
                        own_message = apt_lock_busy_message(
                            "the dpkg lock was held"
                        )
                    if events_note:
                        own_message = f"{own_message}\n\n{events_note}"
                    results_by_key[result_key(app)] = (own_ok, own_message)
            except (HelperUnavailable, OSError) as error:
                fail_group(
                    [app for app in apt_valid_apps
                     if result_key(app) not in results_by_key],
                    str(error),
                )

    # Fresh-eyes fix: a cancel that arrives mid-group can leave a later
    # group unvisited, and an app with no result would otherwise be
    # reported as a failure. Anything that never got a result was never
    # started, so say that.
    if cancel_requested():
        for app in apps:
            if result_key(app) not in results_by_key:
                mark_not_started(app)

    # ------------------------------------------------------------
    # Preserve original order
    # ------------------------------------------------------------
    results = []

    for app in apps:
        key = result_key(app)

        success, message = results_by_key.get(
            key,
            (False, "No removal result."),
        )

        results.append((app, success, message))

    success_count = sum(1 for _, success, _ in results if success)
    not_started_count = sum(
        1
        for _, success, message in results
        if not success and (message or "").startswith(NOT_STARTED_MESSAGE)
    )
    cancelled_count = sum(
        1
        for _, success, message in results
        if not success and (message or "").startswith(CANCELLED_MESSAGE)
    )
    failed_count = len(results) - success_count - cancelled_count - not_started_count

    summary = f"{success_count} removed, {failed_count} failed."
    if cancelled_count or not_started_count:
        summary = (
            f"{success_count} removed, {failed_count} failed, "
            f"{cancelled_count} cancelled, {not_started_count} not started."
        )

    _log_action(f"BATCH_REMOVAL_FINISHED {summary}")

    return results, summary


# ------------------------------------------------------------
# APT Autoremove
# ------------------------------------------------------------


def get_apt_autoremove_preview():
    """
    Simulates apt-get autoremove and returns the list of packages
    that would be removed, plus estimated disk space freed.

    Returns:
        success: bool
        packages: list[str]
        space_freed: str
        raw_output: str
        plan: Plan (S4; binds the confirmed autoremove set to execution)
    """
    cmd = ["apt-get", "--simulate", "autoremove"]
    try:
        returncode, output = _run_command_raw(
            cmd,
            timeout=60,
            env_overrides={"LC_ALL": "C"},
            uses_apt=True,
        )
        if returncode != 0:
            return False, [], "", output or (
                f"APT autoremove simulation failed with exit code {returncode}."
            ), None

        packages = []
        for line in output.splitlines():
            match = re.match(r"^\s*Remv\s+([^\s]+)", line)
            if match:
                package = match.group(1).split(":", 1)[0]
                if package not in packages:
                    packages.append(package)

        # Parse disk space freed
        space_freed = ""
        for line in output.splitlines():
            lower = line.lower()
            if "freed" in lower or "disk space" in lower:
                space_freed = line.strip()
                break

        plan = Plan(
            action="autoremove",
            package_ids=[],
            removed_preview=list(packages),
        )
        return True, packages, space_freed, output, plan

    except OSError as e:
        logger.warning("apt-get autoremove simulation failed: %s", e)
        return False, [], "", str(e), None


def execute_apt_autoremove(output_callback=None, plan=None, cancel=None):
    """
    Executes apt-get autoremove with pkexec.

    S4: requires the :class:`Plan` produced by `get_apt_autoremove_preview`.
    The autoremove set is re-simulated first and the shared policy gate
    (plan binding, critical packages, cascade limit) is applied — the old
    flow ran `autoremove -y` with no gate at all.
    """
    apt_get_command = shutil.which("apt-get") or "/usr/bin/apt-get"

    returncode, simulate_output = _run_command_raw(
        [apt_get_command, "--simulate", "autoremove"],
        timeout=120,
        env_overrides={"LC_ALL": "C"},
        uses_apt=True,
    )
    if returncode != 0:
        _log_action("APT_AUTOREMOVE_BLOCKED reason=simulation-failed")
        # ASYNC-1: the blocked-autoremove message is a mapped sentence;
        # raw simulation output stays in the log.
        return False, describe_exit(
            returncode, simulate_output, "Autoremove simulation"
        )

    actual_removed = _parse_apt_simulation_removed_packages(simulate_output)
    plan_ok, plan_message = check_apt_removal_plan(plan, [], actual_removed)
    if not plan_ok:
        _log_action("APT_AUTOREMOVE_BLOCKED reason=plan-mismatch")
        return False, plan_message

    _log_action(
        "APT_AUTOREMOVE_START helper=apt-autoremove"
        + (" over_cap=1" if plan is not None and plan.cap_override else "")
    )
    try:
        result = helper_client.apt_autoremove(
            plan, output_callback=output_callback, cancel=cancel
        )
    except HelperUnavailable as error:
        return False, f"{error}"
    except OSError as error:
        return False, f"Could not start the privileged helper: {error}"
    if result.cancelled:
        _log_action("APT_AUTOREMOVE_CANCELLED")
        return False, result.message or "Cancelled."

    success = result.ok
    message = result.message or ("Autoremove finished." if success else "Autoremove failed.")
    if success:
        _log_action("APT_AUTOREMOVE_SUCCESS")
        return True, message

    _log_action(f"APT_AUTOREMOVE_FAILED error={message}")
    return False, message


# ------------------------------------------------------------
# Flatpak Unused Runtimes
# ------------------------------------------------------------



