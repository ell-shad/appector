"""Files left behind by applications that are no longer installed (§13.6).

Appector does not guess at leftovers: a folder is offered only when the
system's own records prove its application is gone, and the proof is an
exact name match — never a substring:

* a **removed Debian/Ubuntu package** — the folder's name equals the
  package's base name, the package sits in dpkg's *status* database in a
  removed state (``rc``/``rn``), and no installed package could be the
  folder's real owner (a suite keeps its data under the suite name, so a
  ``libreoffice`` folder next to an installed ``libreoffice-core`` is
  refused);
* a **Flatpak app** — ``~/.var/app/<id>`` next to no registration for
  ``<id>`` in ``flatpak list``;
* a **Snap app** — ``~/snap/<name>`` next to no registration for
  ``<name>`` in ``snap list``.

Two sources of evidence were considered and deliberately rejected:

* package names known only to APT's repositories. On a real system that
  rule offered the *live* data of ``zeitgeist`` (its daemon was running
  under an installed ``zeitgeist-core``) and of ``libreoffice`` (touched
  three days earlier, installed by other means) — a name a repository
  knows proves nothing about a folder.
* dpkg's "available" database. Its ``un`` entries are packages that
  were never installed here, for the same reason.

Only the invoking user's own folders are ever touched: no helper, no
polkit, no root. The Settings cleanup controls apply — a kept path is
never even offered, and the minimum age can only tighten the rule.

Deleting differs from the built-in rules in exactly one way: those never
remove a *directory root*, because a live application may expect it to
exist (BleachBit #2123). A leftover's root belongs to an application
that is gone, so once its files are gone the emptied folder — and the
links and empty folders inside it — go too.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import settings
from .cleanup import (
    _keep_rels,
    apply_overrides,
    delete_walk,
    preview_walk,
)
from .cleanup_rules import (
    KIND_REGULAR,
    KIND_WALK,
    OWNER_SELF,
    SCOPE_USER,
    CleanerRule,
)

# Leftover kinds, each with its own registry of "still installed".
KIND_PACKAGE = "package"
KIND_FLATPAK = "flatpak"
KIND_SNAP = "snap"

# Human labels, shared by the picker rows and the skip messages so every
# surface calls the same folder the same thing.
KIND_LABELS = {
    KIND_PACKAGE: "Removed package",
    KIND_FLATPAK: "Flatpak app data",
    KIND_SNAP: "Snap app data",
}

# A scan lists at most this many folders: a system with hundreds of
# removed packages that each left a folder behind is not a list a person
# can review anyway, and measuring them all would take minutes.
MAX_LISTED = 100

# The single walk rule every leftover uses. Roots are never taken from
# this rule — a leftover's path comes from disk and is passed explicitly
# at each call, so the catalogue constant stays machine-free.
_LEFTOVER_RULE = CleanerRule(
    rule_id="app-leftovers",
    title="Leftover application files",
    scope=SCOPE_USER,
    kind=KIND_WALK,
    roots=(),
    recursive=True,
    min_age_seconds=0,
    owner=OWNER_SELF,
    kinds=(KIND_REGULAR,),
    max_files=50_000,
    summary=(
        "Files inside a folder that belonged to an application that is "
        "no longer installed."
    ),
)

# Public face of the rule above: the system-scope scan (§14 N-9) measures
# its candidates with the same catalogue entry, so both scopes share one
# set of caps, ages and accepted entry kinds.
LEFTOVER_RULE = _LEFTOVER_RULE


@dataclass(frozen=True)
class Leftover:
    """One folder a removed application left behind, already measured."""

    path: str
    kind: str
    name: str
    files: int = 0
    bytes: int = 0


def _run(argv, timeout=60):
    """Run one fixed-argv subprocess; no user value ever reaches argv.

    ``LC_ALL=C`` keeps the parsed output stable whatever the desktop's
    locale is. A timeout becomes an ``OSError`` so every caller has one
    failure path: a note, never a deletion.
    """
    try:
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as error:
        raise OSError(f"{' '.join(argv[:1])} timed out.") from error


def _dpkg_package_states(timeout=30):
    """``(installed, removed)`` base-name sets from dpkg's status database.

    The pattern-less ``dpkg-query -W`` enumerates the *status* database
    only — never ``/var/lib/dpkg/available``, whose ``un`` entries are
    packages that were never installed on this system. Multiarch
    instances (``foo:amd64``, ``foo:i386``) collapse to one base name,
    because they share one folder.

    Raises ``OSError`` when dpkg cannot be read; callers turn that into
    a note, never into a deletion.
    """
    dpkg_query = shutil.which("dpkg-query")
    if not dpkg_query:
        raise OSError("dpkg-query is not available.")
    result = _run(
        [
            dpkg_query,
            "-W",
            "-f=${db:Status-Abbrev}\t${binary:Package}\n",
        ],
        timeout=timeout,
    )
    if result.returncode != 0:
        raise OSError(
            result.stderr.strip()
            or "Could not read the dpkg package database."
        )

    states: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        status, separator, package = line.partition("\t")
        if not separator or not package:
            continue
        states.setdefault(package.strip().split(":", 1)[0], []).append(
            status.strip()
        )

    installed = {
        name
        for name, statuses in states.items()
        if any(status[:2] == "ii" for status in statuses)
    }
    removed = {
        name
        for name, statuses in states.items()
        if name not in installed
        # Desired "remove" with current "config-files" or
        # "not-installed": a package that *was* installed here. Never
        # "u" (unknown) — that is dpkg's never-installed state.
        and any(
            status[:1] == "r" and status[1:2] in ("c", "n")
            for status in statuses
        )
    }
    return installed, removed


def _owned_by_installed(name, installed):
    """True when an *installed* package could be this folder's real owner.

    A suite keeps its data under the suite name: the folder
    ``libreoffice`` next to an installed ``libreoffice-core`` belongs to
    the installed suite, not to a removed metapackage. Both directions
    of a ``-`` extension are refused; the check can only ever remove
    candidates, which is the safe direction.
    """
    for other in installed:
        if (
            other == name
            or other.startswith(name + "-")
            or name.startswith(other + "-")
        ):
            return True
    return False


def _existing_dirs(directory):
    """The plain directories directly inside *directory* (never links)."""
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    dirs = []
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
        except OSError:
            continue
        dirs.append(entry)
    return dirs


def _package_dir_candidates(installed, removed):
    """XDG folders whose exact name is a package dpkg removed."""
    home = Path.home()
    candidates = []
    for base in (home / ".config", home / ".cache", home / ".local" / "share"):
        for entry in _existing_dirs(base):
            name = entry.name
            # Set membership first: the prefix refusal below walks every
            # installed name and is only worth it for real candidates.
            if name not in removed:
                continue
            if _owned_by_installed(name, installed):
                continue
            candidates.append((str(entry), KIND_PACKAGE, name))
    return candidates


def _flatpak_installed_ids():
    """Registered Flatpak app ids, or ``None`` when they could not be read.

    No ``flatpak`` binary means no Flatpak at all: nothing can be
    installed, and every folder under ``~/.var/app`` — a tree flatpak
    alone creates — is a leftover.
    """
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return set()
    result = _run([flatpak, "list", "--app", "--columns=application"])
    if result.returncode != 0:
        return None
    return set(result.stdout.split())


def _snap_installed_names():
    """Registered Snap names, or ``None`` when they could not be read.

    No ``snap`` binary means snapd is gone, so no Snap can be installed
    and every folder under ``~/snap`` is a leftover.
    """
    snap = shutil.which("snap")
    if not snap:
        return set()
    result = _run([snap, "list"])
    if result.returncode != 0:
        return None
    names = set()
    # First line is the column header; the name is column zero.
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if parts:
            names.add(parts[0])
    return names


def _flatpak_candidates(warnings):
    """``~/.var/app/<id>`` folders no longer registered with flatpak."""
    dirs = _existing_dirs(Path.home() / ".var" / "app")
    if not dirs:
        return []
    ids = _flatpak_installed_ids()
    if ids is None:
        warnings.append(
            "Flatpak applications could not be listed, so their data "
            "folders were not checked."
        )
        return []
    return [
        (str(entry), KIND_FLATPAK, entry.name)
        for entry in dirs
        if entry.name not in ids
    ]


def _snap_candidates(warnings):
    """``~/snap/<name>`` folders no longer registered with snapd."""
    dirs = _existing_dirs(Path.home() / "snap")
    if not dirs:
        return []
    names = _snap_installed_names()
    if names is None:
        warnings.append(
            "Snap applications could not be listed (is snapd running?), "
            "so their folders were not checked."
        )
        return []
    return [
        (str(entry), KIND_SNAP, entry.name)
        for entry in dirs
        if entry.name not in names
    ]


def _is_kept(path, keep):
    """True when the keep list protects *path* or one of its ancestors.

    A keep entry equal to a root protects nothing inside the walk (the
    root-relative match never sees it), so a protected folder must be
    dropped before it is ever offered — otherwise the confirm dialog
    would promise to respect a list the deletion then ignored.
    """
    for entry in keep:
        if not isinstance(entry, str) or not entry.startswith("/"):
            continue
        entry = entry.rstrip("/")
        if path == entry or path.startswith(entry + "/"):
            return True
    return False


def find_leftovers(*, keep=(), min_age_hours=0, now=None):
    """Detect *and measure* the folders uninstalled applications left.

    Returns ``(leftovers, warnings)``; nothing is modified. Settings
    only ever tighten: a folder the keep list protects is dropped before
    it is measured, and the minimum age is applied to the measurement
    exactly as it is for the built-in rules. A folder over the safety
    cap is not offered — the delete pass would refuse it anyway, so
    offering it would only promise a confirmation that cannot deliver.
    """
    warnings: list[str] = []
    installed: set[str] = set()
    removed: set[str] = set()
    try:
        installed, removed = _dpkg_package_states()
    except OSError as error:
        warnings.append(f"Package folders could not be checked: {error}")

    candidates = _package_dir_candidates(installed, removed)
    candidates += _flatpak_candidates(warnings)
    candidates += _snap_candidates(warnings)

    # One folder, one row: dedupe and give the picker a stable order.
    seen: set[str] = set()
    unique = []
    for candidate in sorted(candidates, key=lambda item: (item[1], item[2])):
        if candidate[0] in seen:
            continue
        seen.add(candidate[0])
        unique.append(candidate)

    rule = apply_overrides(_LEFTOVER_RULE, min_age_hours=min_age_hours)
    leftovers: list[Leftover] = []
    for index, (path, kind, name) in enumerate(unique):
        if len(leftovers) >= MAX_LISTED:
            warnings.append(
                f"{len(unique) - index} more folder(s) were not listed; "
                "clean these first and search again."
            )
            break
        if _is_kept(path, keep):
            continue
        preview = preview_walk(rule, keep=keep, roots=[path], now=now)
        if preview.capped:
            warnings.append(
                f"{path} holds more than the safety limit "
                f"({rule.max_files} files) and was not offered."
            )
            continue
        leftovers.append(
            Leftover(
                path=path,
                kind=kind,
                name=name,
                files=preview.files,
                bytes=preview.bytes,
            )
        )
    return leftovers, warnings


def reverify(leftovers):
    """Re-check, right before deleting, that each app is still gone.

    The confirmation dialog can stay open while the system changes
    around it — a terminal running ``apt install`` is enough. A folder
    whose application came back, or whose state can no longer be read,
    is skipped: failing closed is the only safe direction. Returns
    ``(still_left, warnings)``.
    """
    warnings: list[str] = []
    kinds = {leftover.kind for leftover in leftovers}

    installed: set[str] | None = None
    flatpak_ids: set[str] | None = None
    snap_names: set[str] | None = None
    unavailable: dict[str, str] = {}

    if KIND_PACKAGE in kinds:
        try:
            installed, _removed = _dpkg_package_states()
        except OSError as error:
            unavailable[KIND_PACKAGE] = (
                f"Package folders could not be verified ({error}) and "
                "were skipped."
            )
    if KIND_FLATPAK in kinds:
        flatpak_ids = _flatpak_installed_ids()
        if flatpak_ids is None:
            unavailable[KIND_FLATPAK] = (
                "Flatpak applications could not be listed; their folders "
                "were skipped."
            )
    if KIND_SNAP in kinds:
        snap_names = _snap_installed_names()
        if snap_names is None:
            unavailable[KIND_SNAP] = (
                "Snap applications could not be listed; their folders "
                "were skipped."
            )

    still_left = []
    for leftover in leftovers:
        if leftover.kind in unavailable:
            if unavailable[leftover.kind] not in warnings:
                warnings.append(unavailable[leftover.kind])
            continue

        path = Path(leftover.path)
        try:
            # Never clean through a link: a folder swapped for one
            # between scan and delete is not the folder that was shown.
            if path.is_symlink() or not path.is_dir():
                warnings.append(
                    f"{leftover.path} is no longer a plain folder and "
                    "was skipped."
                )
                continue
        except OSError:
            warnings.append(
                f"{leftover.path} could not be read and was skipped."
            )
            continue

        registry = {
            KIND_PACKAGE: installed,
            KIND_FLATPAK: flatpak_ids,
            KIND_SNAP: snap_names,
        }.get(leftover.kind)
        if registry is None:
            # Only reachable when a kind was never queried at all; the
            # unavailable map above already covers every failure.
            continue
        if leftover.name in registry or (
            leftover.kind == KIND_PACKAGE
            and _owned_by_installed(leftover.name, registry)
        ):
            warnings.append(
                f"{leftover.name} is installed again; its folder was "
                "skipped."
            )
            continue
        still_left.append(leftover)
    return still_left, warnings


def _prune_root(root, keep_rels):
    """Remove an emptied leftover folder: links and empty folders only.

    Bottom-up, never following a link, only inside *root*, only on
    root's own device (a mount point inside the folder is left alone),
    and never over a path the keep list protects. A folder that still
    holds anything — an unreadable file, a kept file — simply survives
    its ``rmdir`` and is offered again next time.
    """
    try:
        root_stat = os.lstat(root)
    except OSError:
        return
    if not stat.S_ISDIR(root_stat.st_mode):
        return
    root_dev = root_stat.st_dev

    def kept(rel):
        return rel in keep_rels or any(
            rel.startswith(prefix + "/") for prefix in keep_rels
        )

    # Bottom-up: a directory is yielded after its children, so the
    # subtree is already gone when its own rmdir runs.
    for dirpath, dirnames, filenames in os.walk(
        root, topdown=False, followlinks=False
    ):
        try:
            if os.lstat(dirpath).st_dev != root_dev:
                continue
        except OSError:
            continue
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir
        for name in (*filenames, *dirnames):
            rel = name if not rel_dir else f"{rel_dir}/{name}"
            if kept(rel):
                continue
            entry = os.path.join(dirpath, name)
            try:
                # Only links are unlinked here: regular files were the
                # walk's business, and a new one is not ours to remove.
                if os.path.islink(entry):
                    os.unlink(entry)
            except OSError:
                pass
        if rel_dir and not kept(rel_dir):
            try:
                os.rmdir(dirpath)
            except OSError:
                pass
    try:
        os.rmdir(root)
    except OSError:
        pass


def clean(leftover, *, keep=(), min_age_hours=0, now=None):
    """Delete one leftover folder, then the emptied folder itself.

    Returns ``(ok, files, bytes, message)``; ``message`` is empty on a
    plain success and explains any caveat otherwise (a capped pass,
    unreadable entries). The walk re-stats every target between preview
    and unlink, so a file swapped in the meantime survives; the folder
    itself is only removed once nothing is left inside it.
    """
    rule = apply_overrides(_LEFTOVER_RULE, min_age_hours=min_age_hours)
    roots = [leftover.path]
    try:
        deleted = delete_walk(rule, keep=keep, roots=roots, now=now)
    except OSError as error:
        return False, 0, 0, str(error)

    if deleted.capped and deleted.files == 0:
        # The cap was hit while collecting targets: nothing was removed,
        # so this is a refusal, not a partial success.
        return (
            False,
            0,
            0,
            f"the safety limit ({rule.max_files} files) was reached "
            "before anything could be removed",
        )

    caveats = []
    if deleted.capped:
        caveats.append("the safety limit was reached; some files remain")
    if deleted.errors:
        caveats.append(
            f"{deleted.errors} entry(ies) could not be read and were "
            "left in place"
        )

    # Everything the walk deleted is gone; the folder itself, the links
    # and the empty folders inside it go too — the one place Appector
    # removes a directory root, because this application is gone.
    _prune_root(leftover.path, _keep_rels(keep, roots))
    return True, deleted.files, deleted.bytes, "; ".join(caveats)


def removal_candidates(
    manager: str, package_id: str
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Candidate leftover folders for one just-removed identity.

    The single source of the per-manager candidate rules, shared by the
    auto-clean pass (``clean_after_removal``) and the post-removal
    report (§14 N-8): Flatpak ``~/.var/app/<id>``, Snap
    ``~/snap/<name>``, and APT config/cache/share directories whose
    exact name equals the package.

    Returns ``(candidates, notes)``. Non-empty *notes* is the reason the
    caller must stop — the registry could not be read, the identity is
    still present, or the manager is unsupported — and candidates are
    empty in that case; empty notes with empty candidates simply means
    nothing was left behind.
    """
    candidates: list[tuple[str, str, str]] = []  # (path, kind, name)

    home = Path.home()

    if manager == "Flatpak":
        kind = KIND_FLATPAK
        ids = _flatpak_installed_ids()
        if ids is None:
            return [], ["Flatpak registry could not be read."]
        if package_id in ids:
            return [], [f"{package_id} is still installed."]
        candidate = home / ".var" / "app" / package_id
        if candidate.is_dir() and not candidate.is_symlink():
            candidates.append((str(candidate), kind, package_id))
    elif manager == "Snap":
        kind = KIND_SNAP
        names = _snap_installed_names()
        if names is None:
            return [], ["Snap registry could not be read."]
        if package_id in names:
            return [], [f"{package_id} is still installed."]
        candidate = home / "snap" / package_id
        if candidate.is_dir() and not candidate.is_symlink():
            candidates.append((str(candidate), kind, package_id))
    elif manager == "APT":
        kind = KIND_PACKAGE
        try:
            installed, _removed = _dpkg_package_states()
        except OSError as error:
            return [], [f"Package state could not be read: {error}"]
        if package_id in installed or _owned_by_installed(package_id, installed):
            return [], [f"{package_id} is still installed."]
        for base in (home / ".config", home / ".cache", home / ".local" / "share"):
            for entry in _existing_dirs(base):
                if entry.name == package_id:
                    candidates.append((str(entry), kind, package_id))
                    break  # one match per base is enough
    else:
        return [], [f"Unsupported manager: {manager}"]

    return candidates, []


def protected_after_removal(
    manager: str, package_id: str, *, keep: tuple[str, ...] = ()
) -> list[str]:
    """Candidate folders the keep list protects for one removed identity.

    The post-removal report's (§14 N-8) view of what the auto-clean pass
    silently skips: nothing is measured or deleted here, only listed, so
    the user can see which folders their keep list deliberately left
    behind. An empty keep list protects nothing, so the registry checks
    are skipped outright.
    """
    if not keep:
        return []
    candidates, _notes = removal_candidates(manager, package_id)
    return [
        path for path, _kind, _name in candidates if _is_kept(path, keep)
    ]


def clean_after_removal(
    manager: str,
    package_id: str,
    *,
    keep: tuple[str, ...] = (),
    min_age_hours: int = 0,
    now=None,
) -> tuple[int, int, int, list[str]]:
    """Offer to clean one app's leftover folders right after uninstall.

    Called from the removal flow when the Settings toggle is enabled.
    Only the invoking user's own folders are touched; no helper, no
    polkit. Returns ``(folders_removed, files, bytes, notes)``.

    The candidate set comes from :func:`removal_candidates`; each
    candidate is filtered by the keep list and the minimum age, then
    re-verified against the registry (the app must not have come back)
    before ``clean()`` runs.
    """
    warnings: list[str] = []

    candidates, notes = removal_candidates(manager, package_id)
    if notes:
        return 0, 0, 0, notes
    if not candidates:
        return 0, 0, 0, []

    # Apply keep list and age; re-verify each candidate before cleaning.
    still_left, verify_warnings = reverify(
        [
            Leftover(path=path, kind=kind, name=name)
            for path, kind, name in candidates
        ]
    )
    warnings.extend(verify_warnings)

    total_folders = 0
    total_files = 0
    total_bytes = 0
    for leftover in still_left:
        if _is_kept(leftover.path, keep):
            continue
        ok, files, size, message = clean(
            leftover, keep=keep, min_age_hours=min_age_hours, now=now
        )
        if ok:
            total_folders += 1
            total_files += files
            total_bytes += size
            if message:
                warnings.append(f"{leftover.path}: {message}")
        else:
            warnings.append(f"{leftover.path}: {message}")

    return total_folders, total_files, total_bytes, warnings


def auto_clean_after(manager, package_id, *, values=None):
    """The auto-clean pass for one just-removed package (§13.6).

    Returns ``(folders, files, bytes, notes)`` when the Settings toggle
    is on and folders were actually removed, else ``None`` — the toggle
    is off, the identity is not a package-backed one whose folders we
    can prove orphaned, or nothing survived the keep list and the age
    rule. Both removal completion paths (batch and the details window)
    call this, so the policy lives in exactly one place and each caller
    only formats the outcome.
    """
    values = settings.current() if values is None else values
    if not values.get("auto_clean_leftovers"):
        return None
    if str(manager) not in {"APT", "Flatpak", "Snap"} or not package_id:
        return None
    folders, files, size, notes = clean_after_removal(
        str(manager),
        package_id,
        keep=tuple(values["cleanup_keep_paths"]),
        min_age_hours=values["cleanup_min_age_hours"],
    )
    if not folders:
        return None
    return folders, files, size, notes
