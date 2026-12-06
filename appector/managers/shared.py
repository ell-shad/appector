"""Small helpers shared by the package-manager modules (ADR-0002)."""

import os
import shutil
import subprocess
from pathlib import Path

from .._proc import _log_action


def _maybe_delete_source_file(path, delete_source, message):
    if not delete_source:
        return message

    source_path = Path(path).expanduser()
    gio_command = shutil.which("gio")
    if not gio_command:
        warning = (
            "Could not move installation file to Trash because the gio command "
            "is unavailable; the source file was kept."
        )
        _log_action(f"INSTALL_SOURCE_TRASH_FAILED path={source_path} reason=gio-unavailable")
        return f"{message}\n\n{warning}" if message else warning

    try:
        result = subprocess.run(
            [gio_command, "trash", str(source_path.absolute())],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        warning = (
            f"Could not move installation file to Trash {source_path}; "
            f"the source file was kept: {error}"
        )
        _log_action(f"INSTALL_SOURCE_TRASH_FAILED path={source_path} error={error}")
        return f"{message}\n\n{warning}" if message else warning

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "gio trash failed."
        warning = (
            f"Could not move installation file to Trash {source_path}; "
            f"the source file was kept: {detail}"
        )
        _log_action(f"INSTALL_SOURCE_TRASH_FAILED path={source_path} error={detail}")
        return f"{message}\n\n{warning}" if message else warning

    _log_action(f"INSTALL_SOURCE_TRASH_SUCCESS path={source_path}")
    notice = "Moved installation file to Trash after successful installation."
    return f"{message}\n\n{notice}" if message else notice
