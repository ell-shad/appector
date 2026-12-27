"""The post-removal report (roadmap §14 N-8).

A batch removal's results dialog answers "did it work?" and then forgets
everything. This report keeps the three questions a confirmation cannot
answer — what was removed, what the keep list protected, what residual
configuration was intentionally left — as one private file in the state
directory (0600), each section pointing at the flow that can still clean
it.

Gi-free on purpose: the removal controller gathers the data on its
worker thread (dpkg queries and registry checks are subprocesses) and
only the saved path ever reaches the UI. Nothing here may fail a removal
that already succeeded — callers decide what a write error means.
"""

import os
import time
from pathlib import Path

from . import app_leftovers, residual
from .paths import state_dir, write_private_text

REPORT_DIR_NAME = "removal-reports"
REPORT_KEEP = 10

# Real entry points, not decoration: every "clean now" line names a flow
# that exists today — the Clean up chooser (§13.11), the headless verb
# from §14 N-5, or the Settings row that gates the keep list.
REMOVED_HINT = (
    "Clean now: Appector \u2192 Clean up\u2026 \u2192 App leftovers reclaims what "
    "these left behind; `appector leftovers` runs the same scan in a "
    "terminal. Folders outside your home are offered under Clean up\u2026 "
    "\u2192 System leftovers (administrator)."
)
PROTECTED_HINT = (
    "These stay on purpose: remove the entry under Settings \u2192 Cleanup \u2192 "
    "\"Keep these paths\", then reclaim them from App leftovers."
)
RESIDUALS_HINT = (
    "Clean now: Appector \u2192 Clean up\u2026 \u2192 Residual configurations \u2192 "
    "\"Purge leftover APT configurations\u2026\"."
)

# A conffile list is a working set, not a dump: beyond this many paths
# per package the report counts the rest instead of naming them.
MAX_LISTED_PATHS = 10


def report_dir() -> Path:
    """The private directory saved reports live in (0700)."""
    directory = state_dir() / REPORT_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def _section(title, rows, hint, *, with_count=True):
    """Render one section: heading with count, rows, then its hint."""
    lines = [f"{title} ({len(rows)})" if with_count else title]
    if rows:
        lines.extend(f"  {row}" for row in rows)
        lines.append(f"  {hint}")
    else:
        lines.append("  (none)")
    return lines


def build_report(*, removed, protected, residuals, generated=None):
    """Render the report text.

    *removed* is a list of ``(name, manager, package_id)`` triples,
    *protected* a list of ``(name, path)`` pairs (folders the keep list
    refused), and *residuals* a list of ``(package_id, paths)`` pairs
    (dpkg conffiles still on disk after a non-purging removal).
    """
    stamp = generated or time.strftime("%Y-%m-%d %H:%M")

    removed_rows = [
        f"{name} ({manager})" for name, manager, _package_id in removed
    ]
    protected_rows = [f"{path} \u2014 {name}" for name, path in protected]

    residual_rows = []
    residual_files = 0
    for package_id, paths in residuals:
        residual_files += len(paths)
        listed = paths[:MAX_LISTED_PATHS]
        row = f"{package_id}: " + ", ".join(listed)
        if len(paths) > MAX_LISTED_PATHS:
            row += f" \u2026and {len(paths) - MAX_LISTED_PATHS} more"
        residual_rows.append(row)
    residual_title = "Residual configuration left in place"
    if residuals:
        residual_title += (
            f" ({len(residuals)} package"
            f"{'s' if len(residuals) != 1 else ''}, "
            f"{residual_files} file{'s' if residual_files != 1 else ''})"
        )

    lines = [
        "Appector post-removal report",
        f"Generated: {stamp}",
        "",
    ]
    lines += _section("Removed applications", removed_rows, REMOVED_HINT)
    lines.append("")
    lines += _section(
        "Protected by your keep list", protected_rows, PROTECTED_HINT
    )
    lines.append("")
    lines += _section(residual_title, residual_rows, RESIDUALS_HINT,
                      with_count=False)
    lines.append("")
    return "\n".join(lines)


def write_report(text, *, directory=None, now=None):
    """Save *text* as one report file (0600) and prune the old ones.

    The name carries the generation stamp so reports never overwrite
    each other; only the newest :data:`REPORT_KEEP` are kept — a report
    is a receipt for one batch, not an audit log (the activity log is).
    """
    directory = Path(directory) if directory is not None else report_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    path = directory / f"removal-{stamp}.txt"
    suffix = 1
    while path.exists():
        path = directory / f"removal-{stamp}-{suffix}.txt"
        suffix += 1
    write_private_text(path, text)
    _prune(directory)
    return path


def _prune(directory, keep=REPORT_KEEP):
    """Keep only the *keep* newest reports; an unlink failure is not fatal."""
    reports = sorted(Path(directory).glob("removal-*.txt"))
    for stale in reports[:-keep] if keep > 0 else []:
        try:
            stale.unlink()
        except OSError:
            pass


def save_for_batch(results, *, keep=(), now=None):
    """Gather, render and save the report for a finished batch.

    *results* is the removal controller's ``(app, success, message)``
    list. Returns the saved path, or ``None`` when nothing was removed —
    a report about an all-failed batch would say nothing. Gathering runs
    here (registry checks and dpkg queries are subprocesses), so the
    caller must already be off the main loop.
    """
    removed = []
    apt_ids = []
    for app, success, _message in results:
        if not success:
            continue
        manager = str(getattr(app, "manager", "") or "")
        package_id = str(getattr(app, "package_id", "") or "")
        name = str(getattr(app, "name", "") or package_id or "Unknown")
        removed.append((name, manager, package_id))
        if manager == "APT" and package_id:
            apt_ids.append(package_id)

    if not removed:
        return None

    protected = []
    for name, manager, package_id in removed:
        for path in app_leftovers.protected_after_removal(
            manager, package_id, keep=keep
        ):
            protected.append((name, path))

    residuals = []
    if apt_ids:
        details = residual.get_residual_conffile_details(
            apt_ids, timeout=10
        )
        for package_id, paths in details.items():
            existing = [
                path for path in paths if Path(path).is_file()
            ]
            if existing:
                residuals.append((package_id, existing))

    text = build_report(
        removed=removed, protected=protected, residuals=residuals
    )
    return write_report(text, now=now)
