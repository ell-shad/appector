"""Read-only storage-health aggregation (§14 N-6).

One pass over sources the project already owns — the biggest
applications by size, leftover folders, unused Flatpak runtimes,
disabled Snap revisions, duplicate installs and APT autoremove
candidates — shaped into plain sections for the Tools page to render.

This is the policy layer: no GTK, no widgets, and no removal. Every
section only measures and reports, each fails independently (a missing
tool or a failed command becomes an ``unavailable`` or ``error``
section) so one broken source never blanks the page, and rows carry an
``action`` name the controller maps onto an *existing* flow — this
module never starts a transaction itself.

Rows are capped per section (``limit``); the summary always counts the
full set, and every row's action opens the complete flow, so the page
stays a dashboard while the flows remain the lists.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import settings
from .actions import _parse_human_size, app_key, get_apt_autoremove_preview
from .app_leftovers import find_leftovers
from .cleanup import format_bytes
from .managers.flatpak import find_unused_refs, get_flatpak_unused_preview

# Snap stores its payloads here; the section stats these files instead
# of asking snapd — no daemon round-trip, and the file size is exactly
# what a removal would reclaim.
SNAP_DIR = Path("/var/lib/snapd/snaps")

# The Snap notes column marks a superseded, kept revision this way.
SNAP_DISABLED_NOTE = "disabled"


@dataclass(frozen=True)
class HealthRow:
    """One line on the page.

    ``action`` names the existing flow the controller opens when the
    row is activated ("" makes the row informational, not clickable);
    ``target`` is that flow's routing data (an app entry, a path, a
    ref string).
    """

    title: str
    detail: str = ""
    meta: str = ""
    action: str = ""
    target: object = None


@dataclass(frozen=True)
class HealthSection:
    """One block of the page: a title, a state and its rows.

    ``state`` is ``ok`` (rows to show), ``empty`` (checked, nothing
    there), ``unavailable`` (the tool is not on this system) or
    ``error`` (the check failed); the last three render ``message``.
    """

    key: str
    title: str
    state: str = "ok"
    summary: str = ""
    message: str = ""
    rows: tuple = ()


# ---------------------------------------------------------------------------
# Biggest applications
# ---------------------------------------------------------------------------


def _parse_size_text(text):
    """A bare byte count ("123456789") or a human size ("1.2 GB")."""
    text = (text or "").strip()
    if text.isdigit():
        return int(text)
    return _parse_human_size(text)


def _flatpak_size(app):
    """Bytes one Flatpak install occupies, or None if unmeasurable."""
    if not shutil.which("flatpak"):
        return None

    installation = str(getattr(app, "installation", "") or "").strip()
    if installation:
        scope = (
            ["--user"]
            if installation.lower() == "user"
            else [f"--installation={installation}"]
        )
    else:
        # Only when the scanner recorded no installation: the old
        # substring guess over the details text (same as actions).
        details = str(getattr(app, "details", "") or "").lower()
        scope = ["--user"] if "user" in details else ["--system"]

    try:
        result = subprocess.run(
            ["flatpak", "info", "--show-size", *scope, app.package_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode == 0:
            return _parse_size_text(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _snap_size(package_id):
    """Bytes of the installed .snap payloads; 0 when none are found."""
    try:
        total = 0
        for path in SNAP_DIR.glob(f"{package_id}_*.snap"):
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        return total
    except OSError:
        return 0


def _paths_size(app):
    """Bytes of the files the scanner recorded for this install."""
    raw_paths = getattr(app, "removal_paths", None)
    if isinstance(raw_paths, str):
        paths = raw_paths.splitlines()
    elif raw_paths:
        paths = list(raw_paths)
    else:
        paths = [getattr(app, "package_id", "")]

    total = 0
    for value in paths:
        try:
            path = Path(value).expanduser()
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def measure_sizes(apps):
    """Bytes each installed app occupies, keyed by ``app_key``.

    Best effort per manager: APT in one ``dpkg-query`` batch
    (``Installed-Size`` is KiB), Flatpak one ``info --show-size`` per
    install, Snap the ``.snap`` payload files, AppImage/Manual the
    recorded paths. An app nothing measures simply stays at 0 and
    falls out of the ranking — never an error.
    """
    apps = list(apps or [])
    sizes = {}
    apt_apps = []

    for app in apps:
        manager = str(getattr(app, "manager", "") or "")
        package_id = str(getattr(app, "package_id", "") or "")
        if not package_id:
            continue
        if manager == "APT":
            apt_apps.append(app)
        elif manager == "Flatpak":
            sizes[app_key(app)] = _flatpak_size(app) or 0
        elif manager == "Snap":
            sizes[app_key(app)] = _snap_size(package_id)
        elif manager in {"AppImage", "Manual"}:
            sizes[app_key(app)] = _paths_size(app)

    package_ids = list(
        dict.fromkeys(
            str(getattr(app, "package_id", "")) for app in apt_apps
        )
    )
    if package_ids:
        try:
            result = subprocess.run(
                [
                    "dpkg-query",
                    "-W",
                    "-f=${binary:Package}\t${Installed-Size}\n",
                    "--",
                    *package_ids,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                env={**os.environ, "LC_ALL": "C"},
            )
            if result.returncode == 0 or result.stdout:
                by_package = {}
                for line in result.stdout.splitlines():
                    package_id, separator, size_kib = line.partition("\t")
                    if separator and size_kib.isdigit():
                        by_package[package_id] = int(size_kib) * 1024
                for app in apt_apps:
                    sizes[app_key(app)] = by_package.get(
                        str(app.package_id), 0
                    )
        except (OSError, subprocess.TimeoutExpired):
            pass

    return sizes


def _biggest_section(apps, limit):
    if not apps:
        return HealthSection(
            key="biggest",
            title="Biggest applications",
            state="empty",
            message="No applications to measure.",
        )

    sizes = measure_sizes(apps)
    ranked = sorted(
        apps,
        key=lambda app: (
            -sizes.get(app_key(app), 0),
            str(getattr(app, "name", "") or "").lower(),
        ),
    )
    measured = [
        (sizes.get(app_key(app), 0), app)
        for app in ranked
        if sizes.get(app_key(app), 0) > 0
    ]
    if not measured:
        return HealthSection(
            key="biggest",
            title="Biggest applications",
            state="unavailable",
            message="Installed sizes are unavailable for these items.",
        )

    total = sum(size for size, _app in measured)
    rows = tuple(
        HealthRow(
            title=str(getattr(app, "name", "") or app_key(app)),
            detail=(
                f"{getattr(app, 'manager', '')} · "
                f"{getattr(app, 'package_id', '')}"
            ),
            meta=format_bytes(size),
            action="details",
            target=app,
        )
        for size, app in measured[:limit]
    )
    return HealthSection(
        key="biggest",
        title="Biggest applications",
        summary=f"{format_bytes(total)} across {len(apps)} app(s)",
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Leftover folders
# ---------------------------------------------------------------------------


def _leftovers_section(values, now, limit):
    keep = tuple(values.get("cleanup_keep_paths") or ())
    min_age = int(values.get("cleanup_min_age_hours") or 0)
    leftovers, warnings = find_leftovers(
        keep=keep, min_age_hours=min_age, now=now
    )
    message = " ".join(str(warning) for warning in warnings)

    if not leftovers:
        return HealthSection(
            key="leftovers",
            title="Leftover folders",
            state="empty",
            message=message or "No leftover folders found.",
        )

    total = sum(item.bytes for item in leftovers)
    rows = tuple(
        HealthRow(
            title=item.path,
            detail=f"{item.kind} · {item.files} file(s)",
            meta=format_bytes(item.bytes),
            action="leftovers",
            target=item.path,
        )
        for item in leftovers[:limit]
    )
    return HealthSection(
        key="leftovers",
        title="Leftover folders",
        summary=f"{len(leftovers)} folder(s) · {format_bytes(total)}",
        message=message,
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Unused Flatpak runtimes
# ---------------------------------------------------------------------------


def _flatpak_section(limit):
    if not shutil.which("flatpak"):
        return HealthSection(
            key="flatpak-unused",
            title="Unused Flatpak runtimes",
            state="unavailable",
            message="Flatpak is not installed.",
        )

    success, preview_text, raw_output = get_flatpak_unused_preview()
    if not success:
        message = (raw_output or preview_text or "").strip()
        return HealthSection(
            key="flatpak-unused",
            title="Unused Flatpak runtimes",
            state="error",
            message=message or "The Flatpak check failed.",
        )

    refs = find_unused_refs(preview_text)
    if not refs:
        return HealthSection(
            key="flatpak-unused",
            title="Unused Flatpak runtimes",
            state="empty",
            message="No unused runtimes.",
        )

    rows = tuple(
        HealthRow(
            title=ref,
            detail="Unused runtime",
            action="flatpak-unused",
            target=ref,
        )
        for ref in refs[:limit]
    )
    return HealthSection(
        key="flatpak-unused",
        title="Unused Flatpak runtimes",
        summary=f"{len(refs)} runtime(s)",
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Disabled Snap revisions
# ---------------------------------------------------------------------------


def _snap_section(limit):
    if not shutil.which("snap"):
        return HealthSection(
            key="snap-disabled",
            title="Disabled Snap revisions",
            state="unavailable",
            message="Snap is not installed.",
        )

    try:
        result = subprocess.run(
            ["snap", "list", "--all"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return HealthSection(
            key="snap-disabled",
            title="Disabled Snap revisions",
            state="error",
            message=f"The Snap check failed: {error}",
        )

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return HealthSection(
            key="snap-disabled",
            title="Disabled Snap revisions",
            state="error",
            message=detail or "snap list --all failed.",
        )

    disabled = []
    for line in result.stdout.splitlines():
        fields = line.split()
        # Name Version Rev Tracking Publisher Notes — a disabled
        # revision is an extra row for the same snap, marked in Notes.
        if len(fields) >= 6 and SNAP_DISABLED_NOTE in fields[5:]:
            disabled.append((fields[0], fields[2]))

    if not disabled:
        return HealthSection(
            key="snap-disabled",
            title="Disabled Snap revisions",
            state="empty",
            message="No disabled revisions.",
        )

    # One row per snap: several superseded revisions of one snap are
    # one decision, not several.
    by_snap = {}
    for name, revision in disabled:
        by_snap.setdefault(name, []).append(revision)

    rows = tuple(
        HealthRow(
            title=name,
            detail=(
                f"Revision {', '.join(revisions)} — disabled, "
                "kept for rollback"
            ),
            action="",
            target=name,
        )
        for name, revisions in list(by_snap.items())[:limit]
    )
    return HealthSection(
        key="snap-disabled",
        title="Disabled Snap revisions",
        summary=f"{len(disabled)} revision(s) across {len(by_snap)} snap(s)",
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Duplicate installs
# ---------------------------------------------------------------------------


def _duplicates_section(apps, limit):
    groups = {}
    for app in apps:
        if not getattr(app, "is_duplicate", False):
            continue
        members = {app_key(app)}
        members.update(
            str(member)
            for member in (getattr(app, "duplicate_with", None) or ())
        )
        groups.setdefault(frozenset(members), []).append(app)

    if not groups:
        return HealthSection(
            key="duplicates",
            title="Duplicate installs",
            state="empty",
            message="No installs appear more than once.",
        )

    ordered = sorted(
        groups.items(),
        key=lambda item: (-len(item[1]), sorted(item[0])),
    )
    rows = tuple(
        HealthRow(
            title=str(
                getattr(group_apps[0], "name", "") or sorted(members)[0]
            ),
            detail=" · ".join(sorted(members)),
            meta=f"{len(group_apps)} installs",
            action="duplicates",
            target=None,
        )
        for members, group_apps in ordered[:limit]
    )
    return HealthSection(
        key="duplicates",
        title="Duplicate installs",
        summary=f"{len(ordered)} group(s)",
        rows=rows,
    )


# ---------------------------------------------------------------------------
# APT autoremove candidates
# ---------------------------------------------------------------------------


def _autoremove_section(limit):
    success, packages, space_freed, raw_output, _plan = (
        get_apt_autoremove_preview()
    )
    if not success:
        message = (raw_output or "").strip()
        return HealthSection(
            key="autoremove",
            title="Orphaned APT packages",
            state="error",
            message=message or "The APT autoremove check failed.",
        )

    if not packages:
        return HealthSection(
            key="autoremove",
            title="Orphaned APT packages",
            state="empty",
            message="No orphaned packages.",
        )

    rows = tuple(
        HealthRow(
            title=package,
            detail="Auto-installed dependency nothing needs",
            action="autoremove",
            target=package,
        )
        for package in packages[:limit]
    )
    summary = f"{len(packages)} package(s)"
    if str(space_freed or "").strip():
        summary += f" · {space_freed.strip()}"
    return HealthSection(
        key="autoremove",
        title="Orphaned APT packages",
        summary=summary,
        rows=rows,
    )


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------


def collect(apps, *, values=None, now=None, limit=5):
    """All six sections, in page order; one failure never blanks the rest.

    ``values`` defaults to the live settings (the leftover keep list
    and minimum age); ``limit`` caps each section's rows while the
    summaries keep counting the full set.
    """
    apps = list(apps or [])
    if values is None:
        values = settings.current()

    builders = (
        ("biggest", "Biggest applications",
         lambda: _biggest_section(apps, limit)),
        ("leftovers", "Leftover folders",
         lambda: _leftovers_section(values, now, limit)),
        ("flatpak-unused", "Unused Flatpak runtimes",
         lambda: _flatpak_section(limit)),
        ("snap-disabled", "Disabled Snap revisions",
         lambda: _snap_section(limit)),
        ("duplicates", "Duplicate installs",
         lambda: _duplicates_section(apps, limit)),
        ("autoremove", "Orphaned APT packages",
         lambda: _autoremove_section(limit)),
    )

    sections = []
    for key, title, build in builders:
        try:
            sections.append(build())
        except Exception as error:
            # A source this build did not expect to fail still yields
            # its section — as an error block, never a missing one.
            sections.append(
                HealthSection(
                    key=key,
                    title=title,
                    state="error",
                    message=str(error) or type(error).__name__,
                )
            )
    return sections
