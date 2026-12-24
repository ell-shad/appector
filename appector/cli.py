"""Headless read-only commands (§14 N-5).

``appector list | updates | leftovers`` for scripts and SSH sessions,
reusing the non-UI stack the GUI already drives: ``scanners``,
``actions``, ``app_leftovers``, ``settings``. The controllers stay
thin, so nothing here talks to ``appector.ui`` — and no module in the
import chain touches ``gi``, which the subprocess test pins: the
commands must work on a machine without libadwaita.

The contract (stable, for scripting):

* JSON goes to stdout, diagnostics (warnings, notes, errors) to
  stderr, so ``appector list --json | jq`` is never polluted;
* exit codes: ``0`` success, ``1`` failure or an incomplete answer,
  ``2`` usage error (argparse), ``100`` updates available (``updates``
  only — the dnf convention: found something real, act on it);
* like the GUI, never runs as root: privileged work belongs to the
  polkit helper, and a headless run must not weaken that;
* ``list`` scans fresh (the GUI's scan cache is not consulted), so a
  script always sees the current system.

Removal verbs are deliberately absent for now: they join later behind
the same preview → plan → helper chain (roadmap §14 N-5), never as a
``--force`` bypass of the plan binding.
"""

import argparse
import json
import os
import sys

from .export import EXPORT_FIELDS  # stable row shape: the GUI's vocabulary

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_UPDATES_AVAILABLE = 100


def build_command_parser():
    """Parser for the headless verbs; one subparser per command."""
    parser = argparse.ArgumentParser(
        prog="appector",
        description=(
            "Headless, read-only Appector commands "
            "(the GUI needs no arguments)."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser(
        "list",
        help="list installed applications",
        description=(
            "Scan every manager and print the installed applications. "
            "Scans fresh: the GUI's scan cache is not consulted."
        ),
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON document on stdout",
    )

    updates_parser = subparsers.add_parser(
        "updates",
        help="check for available updates (APT, Flatpak, Snap)",
        description=(
            "Check APT, Flatpak and Snap for available updates. "
            "Never asks polkit for root (the background-check mode), "
            "so it can never pop an authentication prompt. "
            "Exit codes: 100 = updates available, 0 = none, "
            "1 = the check failed or was incomplete."
        ),
    )
    updates_parser.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON document on stdout",
    )

    leftovers_parser = subparsers.add_parser(
        "leftovers",
        help="list folders a removed application left behind",
        description=(
            "List leftover folders (residual configurations and "
            "removed-app directories), already measured. Read-only: "
            "cleaning stays in the GUI (Tools → Clean up…)."
        ),
    )
    leftovers_parser.add_argument(
        "--json",
        action="store_true",
        help="emit one JSON document on stdout",
    )
    leftovers_parser.add_argument(
        "--keep",
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "absolute path to protect (repeatable); defaults to the "
            "Settings → Cleanup keep list"
        ),
    )
    leftovers_parser.add_argument(
        "--min-age-hours",
        type=int,
        default=None,
        metavar="N",
        help=(
            "ignore folders younger than N hours; defaults to the "
            "Settings → Cleanup minimum age"
        ),
    )
    return parser


def _emit_json(payload):
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")


def _human_size(count):
    size = float(count)
    unit = "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            break
        size /= 1024
    if unit == "B":
        return f"{int(size)} B"
    return f"{size:.1f} {unit}"


def _warn(message):
    print(message, file=sys.stderr)


# ---------------------------------------------------------------------------
# appector list
# ---------------------------------------------------------------------------


def _app_row(app):
    """One typed JSON row: the GUI export's fields, real JSON types."""
    row = {}
    for field_name in EXPORT_FIELDS:
        value = getattr(app, field_name, None)
        # JSON has no bytes/Path surprises here: AppEntry fields are
        # str/bool/None, and None stays null instead of becoming "".
        row[field_name] = value
    return row


def _cmd_list(arguments):
    from . import scanners

    result = scanners.scan_all()
    rows = [_app_row(app) for app in result.apps]
    sources = [
        {"source": source, "status": status, "message": message}
        for source, status, message in result.source_status
    ]

    if arguments.json:
        _emit_json({"command": "list", "apps": rows, "sources": sources})
        return EXIT_OK

    # A failed source is a warning, not a row: the list is best-effort
    # exactly like the GUI's, and stdout stays parseable. A tool that
    # simply is not installed is a note, not a problem.
    for source in sources:
        if source["status"] == "ok":
            continue
        level = "warning" if source["status"] == "failed" else "note"
        _warn(
            f"{level}: {source['source']} scan "
            f"{source['status']}: {source['message']}"
        )

    if rows:
        print(f"{'MANAGER':<8} {'PACKAGE':<40} {'VERSION':<18} NAME")
        for row in rows:
            print(
                f"{row['manager']:<8} {row['package_id']:<40} "
                f"{(row['version'] or ''):<18} {row['name']}"
            )
    _warn(f"{len(rows)} application(s).")
    return EXIT_OK


# ---------------------------------------------------------------------------
# appector updates
# ---------------------------------------------------------------------------


def _cmd_updates(arguments):
    from . import actions

    # interactive=False: a headless check must never ask polkit for
    # root — the same rule the background GUI check follows.
    success, report = actions.check_available_updates(interactive=False)
    updates = report.get("updates") or []
    errors = report.get("errors") or []
    notes = report.get("notes") or []

    if arguments.json:
        _emit_json(
            {
                "command": "updates",
                "success": bool(success),
                **report,
            }
        )
    else:
        for item in updates:
            scope = item.get("scope")
            prefix = f"{item.get('manager', '')}"
            if scope:
                prefix += f" ({scope})"
            detail = item.get("detail") or ""
            print(f"{prefix} {item.get('id', '')} {detail}".rstrip())
        for note in notes:
            _warn(f"note: {note}")
        for error in errors:
            _warn(f"error: {error}")
        if not updates:
            _warn("No updates found." if success else "The check failed.")

    # Real updates win: the answer is actionable even if another
    # source failed (its failure is on stderr / in the JSON). Nothing
    # found but an incomplete check must not look like "all clear".
    if updates:
        return EXIT_UPDATES_AVAILABLE
    if not success or errors:
        return EXIT_FAILURE
    return EXIT_OK


# ---------------------------------------------------------------------------
# appector leftovers
# ---------------------------------------------------------------------------


def _cmd_leftovers(arguments):
    from . import app_leftovers, settings

    values = settings.current()
    keep = (
        arguments.keep
        if arguments.keep is not None
        else values["cleanup_keep_paths"]
    )
    min_age = (
        arguments.min_age_hours
        if arguments.min_age_hours is not None
        else values["cleanup_min_age_hours"]
    )

    leftovers, warnings = app_leftovers.find_leftovers(
        keep=keep, min_age_hours=min_age
    )
    rows = [
        {
            "path": item.path,
            "kind": item.kind,
            "name": item.name,
            "files": item.files,
            "bytes": item.bytes,
        }
        for item in leftovers
    ]

    if arguments.json:
        _emit_json(
            {"command": "leftovers", "leftovers": rows, "warnings": warnings}
        )
        return EXIT_OK

    for row in rows:
        print(
            f"{row['path']}  [{row['kind']}] {row['name']}  "
            f"{row['files']} file(s), {_human_size(row['bytes'])}"
        )
    for warning in warnings:
        _warn(f"warning: {warning}")
    _warn(f"{len(rows)} leftover(s).")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

_HANDLERS = {
    "list": _cmd_list,
    "updates": _cmd_updates,
    "leftovers": _cmd_leftovers,
}


def run(argv=None):
    """Parse *argv* (the verb included) and execute the headless verb.

    Returns the process exit code; usage errors leave through
    argparse's own ``SystemExit(2)``.
    """
    parser = build_command_parser()
    arguments = parser.parse_args(argv)

    if os.geteuid() == 0:
        # Same invariant as the GUI: Appector's own process is never
        # root — privileged work goes through the polkit helper.
        print(
            "Appector must not be run as root; privileged work goes "
            "through the polkit helper.",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    try:
        return _HANDLERS[arguments.command](arguments)
    except KeyboardInterrupt:
        _warn("Interrupted.")
        return EXIT_FAILURE
    except Exception as error:
        # A headless run must fail with a line a script can log, not
        # a traceback; the action log already carries the detail.
        _warn(f"appector {arguments.command}: {error}")
        return EXIT_FAILURE
