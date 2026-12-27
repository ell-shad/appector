"""Disabled Snap revisions (roadmap §14 N-10; §13.4 / §8 deferral).

`snap` ships no "delete old revision" subcommand of its own, but it
does ship the one command that does this properly:
``snap remove <name> --revision <n>`` removes a single superseded
revision while the snap keeps running on its active one — snapd's own
gate, never a hand-edit of ``/var/lib/snapd``.

Everything here is built around what that command will accept:

- only rows ``snap list --all`` itself marks *disabled* are ever
  offered or accepted — the active revision is not a candidate on
  either side of the wire;
- a revision travels as a ``name:revision`` pair, shape-checked on
  arrival by :func:`valid_pair`;
- the root helper re-lists disabled revisions before executing and
  refuses any pair that is no longer among them, so a revert or a
  refresh between preview and confirm can never delete an active
  revision (snapd would refuse too; we refuse before asking it).

gi-free by design: the root helper imports this module as happily as
the worker thread behind the Tools page does.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .cleanup import format_bytes
from .plans import Plan
from .policy import SNAP_NAME_RE

# Snap stores its squashfs payloads here; a revision's file size is
# exactly what removing that revision reclaims.
SNAP_DIR = Path("/var/lib/snapd/snaps")

# The Notes column marks a superseded, kept revision this way.
DISABLED_NOTE = "disabled"

# One pair, one decision: ``name:revision`` — the name in snapd's own
# alphabet (the shared SNAP_NAME_RE), a positive revision of at most
# ten digits (snapd's own range).
_REVISION_RE = re.compile(r"[1-9][0-9]{0,9}\Z")


def valid_pair(pair) -> bool:
    """True when *pair* is a ``name:revision`` this program may act on."""
    return split_pair(pair) is not None


def split_pair(pair):
    """``(name, revision)`` for a valid pair, else ``None``."""
    if not isinstance(pair, str):
        return None
    name, separator, revision = pair.partition(":")
    if (
        not separator
        # SNAP_NAME_RE ends in "$", which also matches before a trailing
        # newline; a name may never carry one into snapd's argv.
        or "\n" in name
        or "\r" in name
        or not SNAP_NAME_RE.match(name)
        or not _REVISION_RE.match(revision)
    ):
        return None
    return name, revision


def pair(name, revision) -> str:
    """The travelling form of one revision."""
    return f"{name}:{revision}"


def parse_disabled(text):
    """``[(name, revision), …]`` for rows snap itself marked disabled.

    The output is read under ``LC_ALL=C``, so "disabled" is the stable
    marker; anything else — headers, active rows, foreign locales — is
    ignored rather than guessed at.
    """
    pairs = []
    for line in (text or "").splitlines():
        fields = line.split()
        # Name Version Rev Tracking Publisher Notes — a disabled
        # revision is an extra row for the same snap, marked in Notes.
        if len(fields) >= 6 and DISABLED_NOTE in fields[5:]:
            pairs.append((fields[0], fields[2]))
    return pairs


def list_disabled(timeout=30):
    """Live ``(name, revision)`` pairs; ``OSError`` when unusable.

    A missing snap binary, a stopped snapd or a failed command all
    raise: the caller decides how to report it, and nothing is ever
    offered from a list that could not be read.
    """
    executable = shutil.which("snap")
    if not executable:
        raise OSError("snap is not installed.")
    try:
        result = subprocess.run(
            [executable, "list", "--all"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OSError(f"The Snap check failed: {error}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise OSError(detail or "snap list --all failed.")
    return parse_disabled(result.stdout)


def revision_bytes(name, revision) -> int:
    """The payload file's size, or ``0`` when it cannot be read.

    A missing file is not an error worth failing a preview over: the
    confirmation shows the size it could measure and the removal still
    runs snapd's command, which reports what actually happened.
    """
    try:
        return (SNAP_DIR / f"{name}_{revision}.snap").stat().st_size
    except OSError:
        return 0


def describe(pairs) -> str:
    """One human line for the confirmation and the plan's text."""
    total = sum(revision_bytes(name, revision) for name, revision in pairs)
    noun = "revision" if len(pairs) == 1 else "revisions"
    listed = ", ".join(
        f"{name} {revision}" for name, revision in pairs
    )
    return (
        f"Remove {len(pairs)} disabled Snap {noun} "
        f"({format_bytes(total)}) — {listed}."
    )


def build_plan(pairs) -> Plan:
    """Bind exactly the revisions the confirmation showed (S4).

    The set *is* the binding: a disabled revision's payload file never
    changes size, and the root side re-lists the disabled set anyway, so
    what has to travel is which superseded revisions the user saw — the
    same shape as the leftover plan, with ``name:revision`` standing in
    for paths.
    """
    return Plan(
        action="snap-revision",
        package_ids=[pair(name, revision) for name, revision in pairs],
        removed_preview=[],
        text=describe(pairs),
    )
