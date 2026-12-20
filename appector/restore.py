"""Restore planning: selected backup entries -> per-manager install groups.

Roadmap §6.3 step 3. Everything here is read-only — unprivileged APT
simulations and local file probes — so a worker can build the plans
before any privileged execution runs against them. The caller aborts the
whole restore when ``errors`` comes back non-empty, the way
``execute_available_updates`` treats its prepare errors: consent was
given for a plan, and a plan that cannot be built means nothing runs.

Version pinning is best-effort (R1 §9.3): an entry whose recorded version
still resolves is planned as ``name=version``; when the pinned simulation
fails, the planner falls back per package to "latest available" and
reports a warning per affected package instead of failing the restore.
Execution re-simulates root-side, so a version that disappears between
planning and running fails loudly there (ADR-0003).
"""

import re
import shutil
from pathlib import Path

from ._proc import _run_command_raw
from .backup import appimage_sources
from .plans import Plan, check_apt_install_plan
from .policy import (
    _parse_apt_simulation_install_set,
    _parse_apt_simulation_removed_packages,
)
from .result import describe_exit

# A Debian version half of a pin: digits/letters with epoch, tilde and
# plus — the same shape APT_SPEC_RE accepts after "=".
APT_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+:~-]*$")

# Beyond this many pins, probing them one by one after a failed pinned
# simulation costs more than the fallback is worth; fall back wholesale
# with a single warning instead.
PROBE_LIMIT = 40

# Execution order: package managers first (they are the bulk), local
# files last, and the archived application data of those apps last of all
# (it belongs to apps that have just been installed).
_GROUP_ORDER = {"APT": 0, "Flatpak": 1, "Snap": 2, "AppImage": 3, "Manual": 4}


class RestoreError(ValueError):
    """A restore cannot proceed; the message is user-facing."""


def _default_simulate(ids):
    """Unprivileged ``apt-get --simulate install`` of the given ids/specs."""
    command = shutil.which("apt-get")
    if not command:
        return 127, "apt-get is not available."
    returncode, output = _run_command_raw(
        [command, "--simulate", "install", "--", *ids],
        timeout=180,
        env_overrides={"LC_ALL": "C"},
        uses_apt=True,
    )
    return returncode, output


def _member_ids(members):
    return sorted(
        {str(entry.get("package_id") or "") for entry in members}
        - {""}
    )


def _plan_apt(members, simulate):
    warnings = []
    errors = []
    plain_ids = _member_ids(members)
    if not plain_ids:
        return None, warnings, errors

    # Best-effort pins from the recorded versions.
    pinned = {}
    for entry in members:
        package_id = str(entry.get("package_id") or "")
        version = str(entry.get("version") or "").strip()
        if not version:
            continue
        if not APT_VERSION_RE.match(version):
            warnings.append(
                f"{package_id}: the recorded version {version!r} cannot be "
                "pinned; the latest available version will be installed."
            )
            continue
        pinned[package_id] = f"{package_id}={version}"

    ids_to_run = plain_ids
    if not pinned:
        returncode, output = simulate(plain_ids)
    else:
        specs = [pinned.get(package_id, package_id) for package_id in plain_ids]
        returncode, output = simulate(specs)
        if returncode == 0:
            ids_to_run = specs
        elif len(pinned) > PROBE_LIMIT:
            warnings.append(
                "Some recorded versions are no longer available; the latest "
                "available versions will be installed."
            )
            ids_to_run = plain_ids
            returncode, output = simulate(ids_to_run)
        else:
            # Find which pins went stale and fall back per package instead
            # of downgrading the whole group to "latest".
            stale = set()
            for package_id in sorted(pinned):
                spec_rc, _spec_output = simulate([pinned[package_id]])
                if spec_rc != 0:
                    stale.add(package_id)
                    warnings.append(
                        f"{package_id}: the recorded version "
                        f"{pinned[package_id].split('=', 1)[1]} is no longer "
                        "available; the latest available version will be "
                        "installed."
                    )
            if stale:
                ids_to_run = [
                    package_id
                    if package_id in stale
                    else pinned.get(package_id, package_id)
                    for package_id in plain_ids
                ]
                returncode, output = simulate(ids_to_run)

    if returncode != 0:
        # ASYNC-1: dialog-facing text, so the mapped sentence — never the
        # raw simulation output.
        errors.append(
            "APT: " + describe_exit(returncode, output, "APT install simulation")
        )
        return None, warnings, errors

    removed = _parse_apt_simulation_removed_packages(output)
    ok, message = check_apt_install_plan(removed)
    if not ok:
        errors.append("APT: " + message)
        return None, warnings, errors

    install_set = _parse_apt_simulation_install_set(output)
    group = {
        "manager": "APT",
        "scope": None,
        "package_ids": ids_to_run,
        "plan": Plan(
            action="apt-install",
            package_ids=ids_to_run,
            removed_preview=[],
            effects=sorted(install_set),
        ),
    }
    return group, warnings, errors


def _plan_simple(manager, members, plan_action):
    """A group whose plan is just its confirmed set (snap / system flatpak)."""
    ids = _member_ids(members)
    if not ids:
        return None
    return {
        "manager": manager,
        "scope": None,
        "package_ids": ids,
        "plan": Plan(
            action=plan_action,
            package_ids=ids,
            removed_preview=[],
        ),
    }


def _plan_local(members, launchers):
    """AppImage group: copy from an existing local file; Manual never can."""
    warnings = []
    if members and str(members[0].get("manager") or "") == "Manual":
        for entry in members:
            warnings.append(
                f"{entry.get('name') or entry.get('package_id')}: manually "
                "installed apps have no package source to restore from."
            )
        return None, warnings

    sources, unresolved = appimage_sources(members, launchers)
    for entry in unresolved:
        warnings.append(
            f"{entry.get('name') or entry.get('package_id')}: the AppImage "
            "file no longer exists locally; skipped (a backup never "
            "downloads binaries)."
        )
    if not sources:
        return None, warnings
    return {
        "manager": "AppImage",
        "scope": None,
        "package_ids": [],
        "paths": [source for _entry, source in sources],
        "plan": None,
    }, warnings


def _plan_app_data(members, backup_path=None):
    """App data group: unpack the archived copy of each data directory.

    App data entries reference the directories a backup captured (Flatpak
    ``~/.var/app/<id>``, Snap ``~/snap/<name>/current`` and ``common``).
    The bytes live inside the backup's ``<name>.data`` sidecar, so a
    restore writes them back to the *recorded* destination — never to a
    guessed path, and never over a directory that is already there
    (conflict handling is a later roadmap item).
    """
    warnings = []
    archives = []
    destinations = []
    archive_root = None
    if backup_path:
        archive_root = Path(f"{backup_path}.data")
    home = Path.home().resolve()

    for entry in members:
        name = str(entry.get("name") or entry.get("package_id") or "app data")
        destination = str(entry.get("path") or "")
        archive_name = str(entry.get("archive") or "")
        note = str(entry.get("note") or "")

        archive = None
        if archive_root is not None and archive_name:
            candidate = archive_root / archive_name
            if candidate.is_file():
                archive = candidate

        if archive is None or not destination:
            reason = note or "this backup carries no archived copy"
            warnings.append(
                f"{name}: app data not restored ({reason}); "
                f"it would be written to {destination or 'an unknown path'}."
            )
            continue

        # App data always lives in the user's home; an untrusted backup
        # must not be able to aim the unpack at another directory.
        try:
            resolved = Path(destination).resolve()
        except OSError:
            resolved = None
        if resolved is None or not resolved.is_relative_to(home):
            warnings.append(
                f"{name}: app data not restored — the recorded path "
                f"{destination} is outside your home directory."
            )
            continue

        archives.append(archive)
        destinations.append(destination)

    if not archives:
        return None, warnings
    return {
        "manager": "AppData",
        "scope": None,
        "package_ids": [],
        "paths": archives,
        "destinations": destinations,
        "plan": None,
    }, warnings


def plan_restore(entries, *, launchers=(), app_data=(), backup_path=None,
                 simulate=None):
    """Group selected entries and build the plans execution runs against.

    ``entries`` are the selected inventory rows (installed applications),
    ``app_data`` the backup's archived application-data records and
    ``backup_path`` the manifest file they were loaded from, which is what
    locates the ``<name>.data`` sidecar holding the archives.

    Returns ``(groups, warnings, errors)``. Non-empty ``errors`` means
    nothing may run: the caller aborts the whole restore.
    """
    simulate = _default_simulate if simulate is None else simulate
    warnings = []
    errors = []

    grouped = {}
    for entry in entries or ():
        manager = str(entry.get("manager") or "")
        scope = None
        if manager == "Flatpak":
            # Backup rows carry flatpak's own installation column; anything
            # but "system" (including old rows with no value) is user scope,
            # which installs unprivileged as today.
            scope = (
                "system"
                if str(entry.get("installation") or "") == "system"
                else "user"
            )
        grouped.setdefault((manager, scope), []).append(entry)

    groups = []
    ordered = sorted(
        grouped.items(),
        key=lambda item: (
            _GROUP_ORDER.get(item[0][0], 99),
            # Same scope preference as the update batches: user/none first.
            0 if item[0][1] in (None, "user") else 1,
            item[0][1] or "",
        ),
    )
    for (manager, scope), members in ordered:
        group = None
        group_warnings = []
        group_errors = []
        if manager == "APT":
            group, group_warnings, group_errors = _plan_apt(members, simulate)
        elif manager == "Snap":
            group = _plan_simple("Snap", members, "snap-install")
        elif manager == "Flatpak" and scope == "system":
            group = _plan_simple(
                "Flatpak", members, "install-flatpak-system"
            )
            if group is not None:
                group["scope"] = "system"
        elif manager == "Flatpak":
            group = {
                "manager": "Flatpak",
                "scope": "user",
                "package_ids": _member_ids(members),
                "plan": None,  # user scope installs unprivileged
            }
            if not group["package_ids"]:
                group = None
        elif manager in {"AppImage", "Manual"}:
            group, group_warnings = _plan_local(members, launchers)
        else:
            # Unreachable through load_backup (the loader only admits the
            # known managers) — fail closed if it ever happens anyway.
            group_errors.append(
                f"{manager}: Appector cannot restore this package source."
            )

        warnings.extend(group_warnings)
        errors.extend(group_errors)
        if group is not None:
            groups.append(group)

    # Application data goes last: it belongs to applications that the
    # groups above have just installed, and it is unpacked unprivileged
    # into the user's own home directory.
    if app_data:
        data_group, data_warnings = _plan_app_data(app_data, backup_path)
        warnings.extend(data_warnings)
        if data_group is not None:
            groups.append(data_group)

    return groups, warnings, errors
