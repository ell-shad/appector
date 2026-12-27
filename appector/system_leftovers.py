"""System-scope leftovers (roadmap §14 N-9; §13.7 Phase 4).

Folders uninstalled applications left *outside the invoking user's
home*: system Flatpak app data, snap data, and other users' XDG
folders. The evidence is the same as the user-scope scan — the identity
must be provably gone from its own registry — plus one rule that makes
this safe to run as root: every candidate must be a direct child of a
catalogue parent, in normalised absolute form. Neither the GUI nor a
tampered request can ever name an arbitrary path, because the same
:func:`is_candidate_path` gate runs in the scan, in the helper's request
validation, and again before every deletion.

The helper imports this module too: the preview action measures with
this code and the delete action re-measures with it, so both sides of
the plan gate read the same roots, registries and caps.

Like the user-scope scan this module is gi-free — it runs inside the
root helper as happily as inside a worker thread.
"""

from __future__ import annotations

import os
import pwd
import re
from pathlib import Path, PurePosixPath

from . import app_leftovers, cleanup
from .plans import Plan

# The catalogue of parents. A candidate is always a *direct child* of one
# of these; nothing deeper and nothing else is ever offered or accepted.
FLATPAK_APP_ROOT = "/var/lib/flatpak/app"
SNAP_ROOT = "/var/snap"
HOME_ROOT = "/home"
# Inside a home: three shallow families plus the two-part XDG share dir.
HOME_SHALLOW_BASES = (".config", ".cache", "snap")
HOME_DEEP_PARENTS = ((".var", "app"), (".local", "share"))

_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9._+-]+\Z")


def _safe_name(name) -> bool:
    """A single path component this program may act on.

    No separators (a component cannot contain one), no traversal, no
    control characters, and a length the filesystem would accept
    anyway. The pattern covers package names, Flatpak ids, snap names
    and user names as they occur in practice — anything else is refused,
    which only ever removes candidates.
    """
    return bool(name) and len(name) <= 255 and bool(_SAFE_NAME_RE.match(name))


def is_candidate_path(path) -> bool:
    """True when *path* is a folder this catalogue may ever delete.

    The shape is fixed in code: normalised, absolute, and a direct child
    of a catalogue parent — ``/var/lib/flatpak/app/<id>``,
    ``/var/snap/<name>``, or ``/home/<user>/.var/app/<id>``,
    ``/home/<user>/snap/<name>``,
    ``/home/<user>/{.config,.cache,.local/share}/<name>``. Anything
    else — a traversal attempt, a deeper path, a foreign root, a
    non-normalised spelling — fails, so a request can only ever name a
    folder the scan itself would offer.
    """
    if not isinstance(path, str) or not path or "\n" in path or "\0" in path:
        return False
    if not path.startswith("/") or os.path.normpath(path) != path:
        return False

    parts = PurePosixPath(path).parts

    for root in (FLATPAK_APP_ROOT, SNAP_ROOT):
        prefix = PurePosixPath(root).parts
        if parts[: len(prefix)] == prefix:
            return len(parts) == len(prefix) + 1 and _safe_name(parts[-1])

    home = PurePosixPath(HOME_ROOT).parts
    if parts[: len(home)] != home or len(parts) <= len(home):
        return False
    rest = parts[len(home) :]  # (user, …)
    if not _safe_name(rest[0]):
        return False
    if len(rest) == 3 and rest[1] in HOME_SHALLOW_BASES:
        return _safe_name(rest[2])
    if len(rest) == 4 and tuple(rest[1:3]) in HOME_DEEP_PARENTS:
        return _safe_name(rest[3])
    return False


def invoking_home():
    """The home of the user who authorised this run, or ``None``.

    pkexec records the real user in ``PKEXEC_UID``; skipping that home
    keeps the user-scope folders out of the system scan instead of
    offering them twice. Without the variable (a direct root run) there
    is no home to skip — a duplication nuisance at worst, never a safety
    question, because every folder still has to pass the same evidence.
    """
    uid = os.environ.get("PKEXEC_UID", "")
    if not uid.isdigit():
        return None
    try:
        return pwd.getpwuid(int(uid)).pw_dir
    except (KeyError, OSError, ValueError):
        return None


def _registries(warnings):
    """Read every registry the evidence depends on; ``None`` means unusable.

    A registry that cannot be read makes its whole family unofferable —
    failing closed is the only safe direction, exactly as in the
    user-scope scan.
    """
    installed: set[str] = set()
    removed: set[str] = set()
    try:
        installed, removed = app_leftovers._dpkg_package_states()
    except OSError as error:
        warnings.append(f"Package folders could not be checked: {error}")

    flatpak_ids = app_leftovers._flatpak_installed_ids()
    if flatpak_ids is None:
        warnings.append(
            "Flatpak applications could not be listed, so their data "
            "folders were not checked."
        )
    snap_names = app_leftovers._snap_installed_names()
    if snap_names is None:
        warnings.append(
            "Snap applications could not be listed (is snapd running?), "
            "so their folders were not checked."
        )
    return installed, removed, flatpak_ids, snap_names


def _flatpak_candidates(ids):
    """System Flatpak app folders no longer registered with flatpak."""
    return [
        (str(entry), app_leftovers.KIND_FLATPAK, entry.name)
        for entry in app_leftovers._existing_dirs(Path(FLATPAK_APP_ROOT))
        if entry.name not in ids
    ]


def _snap_candidates(names):
    """System snap folders no longer registered with snapd."""
    return [
        (str(entry), app_leftovers.KIND_SNAP, entry.name)
        for entry in app_leftovers._existing_dirs(Path(SNAP_ROOT))
        if entry.name not in names
    ]


def _home_candidates(home, installed, removed, flatpak_ids, snap_names):
    """One other user's leftovers: app data and exact-name XDG folders."""
    candidates = []
    if flatpak_ids is not None:
        for entry in app_leftovers._existing_dirs(home / ".var" / "app"):
            if entry.name not in flatpak_ids:
                candidates.append(
                    (str(entry), app_leftovers.KIND_FLATPAK, entry.name)
                )
    if snap_names is not None:
        for entry in app_leftovers._existing_dirs(home / "snap"):
            if entry.name not in snap_names:
                candidates.append(
                    (str(entry), app_leftovers.KIND_SNAP, entry.name)
                )
    for base in (
        home / ".config",
        home / ".cache",
        home / ".local" / "share",
    ):
        for entry in app_leftovers._existing_dirs(base):
            name = entry.name
            # The user-scope rules, unchanged: an exact match against a
            # package dpkg removed, and a suite's own folder is never
            # mistaken for a removed metapackage's.
            if name not in removed:
                continue
            if app_leftovers._owned_by_installed(name, installed):
                continue
            candidates.append((str(entry), app_leftovers.KIND_PACKAGE, name))
    return candidates


def scan(*, keep=(), min_age_hours=0, now=None):
    """Measure every system-scope leftover folder; nothing is modified.

    Returns ``(leftovers, warnings)`` like
    :func:`app_leftovers.find_leftovers`, under the same listing cap,
    keep list and age overrides. The invoking user's own home is
    skipped: those folders belong to the user-scope scan, and offering
    the same path twice would be noise.
    """
    warnings: list[str] = []
    installed, removed, flatpak_ids, snap_names = _registries(warnings)

    candidates = []
    if flatpak_ids is not None:
        candidates += _flatpak_candidates(flatpak_ids)
    if snap_names is not None:
        candidates += _snap_candidates(snap_names)

    skip = {str(Path.home()), invoking_home()}
    for home in app_leftovers._existing_dirs(Path(HOME_ROOT)):
        if str(home) in skip:
            continue
        candidates += _home_candidates(
            home, installed, removed, flatpak_ids, snap_names
        )

    # One folder, one row: dedupe, keep a stable order, and drop
    # anything the catalogue shape would refuse — the invariant the
    # delete side relies on.
    seen: set[str] = set()
    unique = []
    for path, kind, name in sorted(candidates, key=lambda item: item[0]):
        if path in seen or not is_candidate_path(path):
            continue
        seen.add(path)
        unique.append((path, kind, name))

    rule = cleanup.apply_overrides(
        app_leftovers.LEFTOVER_RULE, min_age_hours=min_age_hours
    )
    leftovers: list[app_leftovers.Leftover] = []
    for index, (path, kind, name) in enumerate(unique):
        if len(leftovers) >= app_leftovers.MAX_LISTED:
            warnings.append(
                f"{len(unique) - index} more folder(s) were not listed; "
                "clean these first and search again."
            )
            break
        if app_leftovers._is_kept(path, keep):
            continue
        preview = cleanup.preview_walk(rule, keep=keep, roots=[path], now=now)
        if preview.capped:
            warnings.append(
                f"{path} holds more than the safety limit "
                f"({rule.max_files} files) and was not offered."
            )
            continue
        leftovers.append(
            app_leftovers.Leftover(
                path=path,
                kind=kind,
                name=name,
                files=preview.files,
                bytes=preview.bytes,
            )
        )
    return leftovers, warnings


def filter_kept(leftovers, keep):
    """Drop the folders the user's keep list protects.

    The keep list lives in *this* user's settings, so it is applied
    client-side and never travels: the root side only ever deletes the
    paths that were confirmed, and a kept folder is simply never among
    them.
    """
    if not keep:
        return list(leftovers)
    return [
        item for item in leftovers if not app_leftovers._is_kept(item.path, keep)
    ]


def describe(leftovers) -> str:
    """One human line for the confirmation and the plan's text."""
    total = sum(item.bytes for item in leftovers)
    noun = "folder" if len(leftovers) == 1 else "folders"
    return (
        f"Remove {len(leftovers)} leftover {noun} "
        f"({cleanup.format_bytes(total)}) left behind by applications "
        "that are no longer installed."
    )


def build_plan(leftovers) -> Plan:
    """Bind exactly the folders the user is about to confirm (S4).

    The plan carries the paths and the amounts the selection showed; the
    helper re-measures root-side and refuses when the set differs or the
    data grew — the same gate the APT cleaner uses, with the path set
    standing in for the rule id.
    """
    return Plan(
        action="cleanup-leftovers",
        package_ids=[item.path for item in leftovers],
        removed_preview=[
            f"files:{sum(item.files for item in leftovers)}",
            f"bytes:{sum(item.bytes for item in leftovers)}",
        ],
        text=describe(leftovers),
    )
