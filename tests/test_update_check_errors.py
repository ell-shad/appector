"""Update-check error lists are mapped sentences, never raw output (ASYNC-1).

``check_available_updates`` and ``prepare_available_updates`` used to
append raw command output to the ``errors`` list the results dialog
renders verbatim. These cases pin the mapping at the source: a lock
complaint becomes the shared busy wording, apt/flatpak/snap error lines
are quoted as the reason, and multi-line noise never reaches the
dialog. Only the command layer is stubbed — the grouping, parsing and
error bookkeeping run for real.
"""

import subprocess
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import actions
from appector.result import apt_lock_busy_message

# Every binary the check probes, so no test ever runs a real command.
_ALL_TOOLS = {
    "apt": "/usr/bin/apt",
    "apt-get": "/usr/bin/apt-get",
    "flatpak": "/usr/bin/flatpak",
    "snap": "/usr/bin/snap",
}


def _which(*present):
    """Only the named tools exist; the others report absent."""
    present = set(present)
    return lambda name: _ALL_TOOLS.get(name) if name in present else None


def _check_updates(*, present, apt=(0, ""), flatpak=None, flatpak_error=None,
                   snap=None):
    """Run the real check with every command layer stubbed."""
    with ExitStack() as stack:
        stack.enter_context(
            patch("appector.actions.shutil.which", side_effect=_which(*present))
        )
        stack.enter_context(
            patch(
                "appector.actions._run_command_raw",
                return_value=apt,
            )
        )
        stack.enter_context(
            patch("appector.actions.apt_lists_age_days", return_value=1.0)
        )
        # Hermetic home: the AppImage source scans ~/Applications and
        # ~/Downloads for real, so files in the developer's home would
        # leak into these error-mapping assertions.
        stack.enter_context(
            patch(
                "pathlib.Path.home",
                return_value=Path("/nonexistent-appector-test-home"),
            )
        )
        if "flatpak" in present:
            stack.enter_context(
                patch(
                    "appector.actions.subprocess.run",
                    return_value=flatpak,
                    side_effect=flatpak_error,
                )
            )
        elif "snap" in present:
            stack.enter_context(
                patch("appector.actions.subprocess.run", return_value=snap)
            )
        _success, result = actions.check_available_updates()
    return result["errors"]


class AptUpdateCheckErrorTests(unittest.TestCase):
    def _errors(self, returncode, output):
        return _check_updates(
            present=("apt",), apt=(returncode, output)
        )

    def test_a_lock_complaint_becomes_the_shared_busy_wording(self):
        raw = (
            "Reading package lists... Done\n"
            "E: Could not get lock /var/lib/dpkg/lock-frontend (apt)"
        )
        errors = self._errors(100, raw)

        self.assertEqual(
            errors[0],
            apt_lock_busy_message("the APT update check run"),
        )
        self.assertNotIn("Reading package lists", errors[0])

    def test_apt_error_line_is_quoted_and_the_rest_dropped(self):
        raw = (
            "E: Unable to locate package frobnicator\n"
            "second line must never reach the dialog\n"
        )
        errors = self._errors(100, raw)

        self.assertEqual(
            errors[0],
            "APT update check failed: E: Unable to locate package frobnicator",
        )
        self.assertNotIn("second line", errors[0])

    def test_empty_failure_output_still_reports_the_exit_code(self):
        errors = self._errors(100, "")

        self.assertEqual(errors[0], "APT update check failed (exit code 100).")


class FlatpakUpdateCheckErrorTests(unittest.TestCase):
    def test_flatpak_stderr_is_reduced_to_its_error_line(self):
        result = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "error: Unable to load summary from remote flathub\n"
                "second line must never reach the dialog\n"
            ),
        )
        errors = _check_updates(present=("apt", "flatpak"), flatpak=result)

        # Both Flatpak scopes run concurrently, so the order of errors is
        # non-deterministic: check membership instead of index.
        self.assertIn(
            "Flatpak update check (user) failed: "
            "error: Unable to load summary from remote flathub",
            errors,
        )
        self.assertNotIn("second line", " ".join(errors))

    def test_a_flatpak_timeout_gets_the_canonical_timeout_wording(self):
        error = subprocess.TimeoutExpired(
            cmd=["flatpak", "remote-ls"], timeout=120
        )
        errors = _check_updates(
            present=("apt", "flatpak"), flatpak_error=error
        )

        self.assertIn(
            "The Flatpak update check (user) timed out and was stopped.",
            errors,
        )


class SnapUpdateCheckErrorTests(unittest.TestCase):
    def test_snap_error_line_is_quoted_and_the_rest_dropped(self):
        result = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "error: cannot perform the following tasks:\n"
                "because the network is not available\n"
            ),
        )
        errors = _check_updates(present=("apt", "snap"), snap=result)

        self.assertEqual(
            errors[0],
            "Snap update check failed: "
            "error: cannot perform the following tasks:",
        )
        self.assertNotIn("network is not available", errors[0])


class UpgradeSimulationErrorTests(unittest.TestCase):
    def test_simulation_failure_output_is_mapped_not_appended(self):
        updates = [
            {"manager": "APT", "scope": None, "id": "vim", "detail": "x"}
        ]
        raw = (
            "E: Unable to locate package vim\n"
            "second line must never reach the dialog\n"
        )
        with (
            patch("appector.actions.shutil.which", side_effect=_which("apt-get")),
            patch(
                "appector.actions._run_command_raw",
                return_value=(100, raw),
            ),
        ):
            plans, errors = actions.prepare_available_updates(updates)

        self.assertEqual(plans, [])
        self.assertEqual(
            errors[0],
            "APT upgrade simulation failed: E: Unable to locate package vim",
        )
        self.assertNotIn("second line", errors[0])


if __name__ == "__main__":
    unittest.main()
