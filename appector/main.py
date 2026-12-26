"""Command-line entry point.

Deliberately free of GTK imports at module level so `appector --version`,
the root-refusal check, and CLI error paths work (and are tested) on
headless systems where libadwaita is not installed. The GUI is imported
lazily only after those checks pass.

A leading verb (`list`, `updates`, `leftovers`, `install`) dispatches to
the headless commands in :mod:`appector.cli` instead of the GUI;
everything else is a GUI invocation (optionally with install files to
review).
"""

import argparse
import os
import sys

from . import __version__

# Headless verbs, checked before the GUI parser so `appector list` is
# a command and not mistaken for a file to open (§14 N-5); `install`
# is the file-install verb of §14 N-7 (no GUI needed).
_COMMANDS = ("list", "updates", "leftovers", "install")


def build_argument_parser():
    parser = argparse.ArgumentParser(
        prog="appector",
        description="Open the Appector Linux application manager.",
        epilog=(
            "headless commands: 'appector list', 'appector updates', "
            "'appector leftovers' and 'appector install' — add --help "
            "to any of them."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "files",
        metavar="FILE",
        nargs="*",
        help=(
            "install files to review (.deb, .flatpakref, .flatpak, "
            ".AppImage)"
        ),
    )
    return parser


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in _COMMANDS:
        # Headless path: no GUI import anywhere in this branch.
        from . import cli

        return cli.run(raw)

    parser = build_argument_parser()
    arguments = parser.parse_args(argv)

    if os.geteuid() == 0:
        print(
            "Appector is a desktop application and must not be run as root.",
            file=sys.stderr,
        )
        return 1

    # Imported lazily: this is the first point that genuinely needs GTK.
    from .app import AppectorApp

    app = AppectorApp()
    if arguments.files:
        app.hold_files_to_open(arguments.files)
    return app.run(None)
