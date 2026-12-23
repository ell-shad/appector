"""No message a dialog renders interpolates command output (ASYNC-1).

``describe_exit()`` is the single exit-code/stderr -> sentence mapping.
``test_op_result.py`` pins the mapper itself; ``test_update_check_errors.py``
pins the update-check error lists. These cases pin the *last* migration:
every message an ``execute_*`` function or a helper handler hands back is a
curated sentence, and the two "did not confirm" tails no longer append the
successful ``apt -s`` plan as evidence.

Only the command/helper layer is stubbed. The gates, the grouping and the
error bookkeeping all run for real, so a mapping that is dropped from the
source makes the matching case here fail.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from appector import actions, helper, residual
from appector.helper_client import HelperResult
from appector.managers import flatpak
from appector.models import AppEntry
from appector.plans import Plan
from appector.result import apt_lock_busy_message

# The second line stands in for the rest of a command's output: apt prints
# a wall of text after its one-line summary, and none of it belongs in a
# dialog.
_RAW = (
    "Reading package lists... Done\n"
    "E: Unable to locate package demo-pkg\n"
    "second line must never reach the dialog"
)
_REASON = "E: Unable to locate package demo-pkg"


def _app(manager="APT", package_id="demo-pkg", **extra):
    return SimpleNamespace(
        manager=manager, package_id=package_id, name=package_id, **extra
    )


def _apt(name, package_id=None):
    return AppEntry(
        name=name,
        manager="APT",
        source="Ubuntu 24.04",
        package_id=package_id if package_id is not None else name.lower(),
        version="1.0",
    )


class ExecuteUpdatesMessageTests(unittest.TestCase):
    """``execute_available_updates`` summary lines are mapped sentences."""

    def test_apt_upgrade_simulation_failure_quotes_only_the_reason(self):
        updates = [{"manager": "APT", "scope": None, "id": "demo-pkg"}]

        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: (
                    "/usr/bin/apt-get" if name in ("apt", "apt-get") else None
                ),
            ),
            # prepare_available_updates previews first (rc 0, no removals),
            # then the S4 re-simulation immediately before the run fails.
            patch(
                "appector.actions._run_command_raw",
                side_effect=[(0, "Inst demo-pkg (1.0 Ubuntu)"), (100, _RAW)],
            ),
        ):
            ok, summary = actions.execute_available_updates(updates)

        self.assertFalse(ok)
        self.assertIn(_REASON, summary)
        self.assertNotIn("second line", summary)

    def test_a_snap_update_goes_through_the_privileged_helper(self):
        # G-06: running `snap refresh` as the user only printed
        # "access denied (try with sudo)"; the helper authorizes it.
        updates = [{"manager": "Snap", "scope": None, "id": "firefox"}]
        upgraded = HelperResult(ok=True, message="Updated.")
        with (
            patch.object(
                actions, "prepare_available_updates", return_value=({}, [])
            ),
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: (
                    "/usr/bin/snap" if name == "snap" else None
                ),
            ),
            patch.object(
                actions.helper_client, "snap_update", return_value=upgraded
            ) as snap_update,
            patch("appector.actions._run_command_stream") as stream,
        ):
            ok, summary = actions.execute_available_updates(updates)

        self.assertTrue(ok)
        self.assertIn("Snap: updated 1 item(s).", summary)
        self.assertEqual(snap_update.call_args.args[0], ["firefox"])
        stream.assert_not_called()

    def test_a_user_flatpak_update_failure_is_mapped(self):
        updates = [{"manager": "Flatpak", "scope": "user", "id": "org.example.App"}]

        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: (
                    "/usr/bin/flatpak" if name == "flatpak" else None
                ),
            ),
            patch(
                "appector.actions._run_command_stream",
                return_value=(False, _RAW),
            ),
        ):
            ok, summary = actions.execute_available_updates(updates)

        self.assertFalse(ok)
        self.assertIn(_REASON, summary)
        self.assertNotIn("second line", summary)


class ExecuteRemovalMessageTests(unittest.TestCase):
    """Single-item removal results are sentences, not the command's stdout."""

    def setUp(self):
        patcher = patch(
            "appector.actions.running_package_manager", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, returncode, output):
        app = _app(
            manager="Flatpak",
            package_id="org.example.App",
            installation="user",
            details="",
        )
        with (
            patch.object(actions, "is_blocked", return_value=False),
            patch.object(actions, "can_remove", return_value=True),
            patch.object(
                actions.shutil, "which", return_value="/usr/bin/flatpak"
            ),
            patch.object(
                actions, "_run_command_raw", return_value=(returncode, output)
            ),
            patch.object(actions, "_log_action"),
        ):
            return actions.execute_removal(app)

    def test_a_successful_removal_reports_removed_not_the_stdout(self):
        success, message = self._run(0, "Uninstalling org.example.App\nsecond line")

        self.assertTrue(success)
        self.assertEqual(message, "Removed.")

    def test_a_failed_removal_quotes_only_the_reason(self):
        success, message = self._run(1, _RAW)

        self.assertFalse(success)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)

    def test_a_held_lock_becomes_the_shared_busy_wording(self):
        success, message = self._run(
            100, "E: Could not get lock /var/lib/dpkg/lock-frontend"
        )

        self.assertFalse(success)
        self.assertEqual(message, apt_lock_busy_message("the Flatpak removal run"))


class ExecuteAptRemovalMessageTests(unittest.TestCase):
    """``execute_apt_removal`` never returns the raw simulation output."""

    def setUp(self):
        patcher = patch(
            "appector.actions.running_package_manager", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_failed_re_simulation_is_a_mapped_sentence(self):
        with (
            patch.object(
                actions,
                "simulate_apt_remove_multiple",
                return_value=(False, _RAW, []),
            ),
            patch.object(actions, "_log_action"),
        ):
            success, message = actions.execute_apt_removal(_app(), plan=None)

        self.assertFalse(success)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)


class ExecuteBatchRemovalMessageTests(unittest.TestCase):
    """Batch results keep one mapped sentence per app."""

    def setUp(self):
        patcher = patch(
            "appector.actions.running_package_manager", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_failed_user_flatpak_removal_is_mapped(self):
        app = _app(
            manager="Flatpak",
            package_id="org.example.App",
            installation="user",
            details="",
        )
        with (
            patch.object(
                actions, "_run_command_raw", return_value=(1, _RAW)
            ),
            patch.object(
                actions.shutil, "which", return_value="/usr/bin/flatpak"
            ),
            patch.object(actions, "_log_action"),
        ):
            results, _summary = actions.execute_batch_removal([app])

        _app_obj, success, message = results[0]
        self.assertFalse(success)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)

    def test_a_failed_batch_simulation_gives_every_app_the_same_sentence(self):
        with (
            patch.object(
                actions,
                "simulate_apt_remove_multiple",
                return_value=(False, _RAW, []),
            ),
            patch.object(actions, "_log_action"),
        ):
            results, _summary = actions.execute_batch_removal([_app()])

        _app_obj, success, message = results[0]
        self.assertFalse(success)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)


class FlatpakCleanupMessageTests(unittest.TestCase):
    """``execute_flatpak_unused_cleanup`` reports a sentence per scope."""

    def test_a_failed_cleanup_does_not_paste_the_stream_into_the_dialog(self):
        with (
            patch.object(
                flatpak.shutil, "which", return_value="/usr/bin/flatpak"
            ),
            patch.object(
                flatpak,
                "_run_command_stream",
                return_value=(False, _RAW),
            ),
            patch.object(flatpak, "_log_action"),
        ):
            ok, message = flatpak.execute_flatpak_unused_cleanup()

        self.assertFalse(ok)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)


class PreviewTailTests(unittest.TestCase):
    """The "did not confirm" tails are curated, never a raw plan dump."""

    def test_the_single_preview_does_not_append_the_successful_plan(self):
        plan_text = "The following packages will be REMOVED:\n  vim\nsecond line"

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, plan_text, []),
        ):
            success, message, plan, _warnings = actions.prepare_apt_removal(
                _apt("Nano", "nano")
            )

        self.assertFalse(success)
        self.assertIn("did not confirm removal of 'nano'", message)
        self.assertNotIn("REMOVED", message)
        self.assertIsNone(plan)

    def test_the_batch_preview_does_not_append_the_successful_plan(self):
        plan_text = "The following packages will be REMOVED:\n  vim\nsecond line"

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, plan_text, ["nano"]),
        ):
            preview = actions.prepare_apt_batch_preview(
                [_apt("Nano", "nano"), _apt("Vim", "vim")]
            )

        self.assertFalse(preview["apt_ok"])
        self.assertIn("did not confirm removal for:", preview["preview"])
        self.assertIn("vim", preview["preview"])
        self.assertNotIn("REMOVED", preview["preview"])


class HelperHandlerMessageTests(unittest.TestCase):
    """The root-side handlers hand the UI a mapped sentence too."""

    def _which_apt(self):
        return patch(
            "appector.helper.shutil.which", return_value="/usr/bin/apt-get"
        )

    def test_remove_apt_simulation_failure_is_mapped(self):
        with (
            self._which_apt(),
            patch(
                "appector.helper._simulate_apt",
                return_value=(100, _RAW, []),
            ),
        ):
            result = helper.handle_remove_apt(
                {"packages": ["demo-pkg"], "plan": None, "purge": False}, None
            )

        self.assertFalse(result["ok"])
        self.assertIn(_REASON, result["message"])
        self.assertNotIn("second line", result["message"])

    def test_apt_upgrade_simulation_failure_is_mapped(self):
        plan = Plan(
            action="apt-upgrade", package_ids=["demo-pkg"], removed_preview=[]
        )
        with (
            self._which_apt(),
            patch(
                "appector.helper._simulate_apt",
                return_value=(100, _RAW, []),
            ),
        ):
            result = helper.handle_apt_upgrade(
                {"packages": ["demo-pkg"], "plan": plan}, None
            )

        self.assertFalse(result["ok"])
        self.assertIn(_REASON, result["message"])
        self.assertNotIn("second line", result["message"])

    def test_autoremove_simulation_failure_is_mapped(self):
        plan = Plan(action="autoremove", package_ids=[], removed_preview=[])
        with (
            self._which_apt(),
            patch(
                "appector.helper._simulate_apt",
                return_value=(100, _RAW, []),
            ),
        ):
            result = helper.handle_apt_autoremove({"plan": plan}, None)

        self.assertFalse(result["ok"])
        self.assertIn(_REASON, result["message"])
        self.assertNotIn("second line", result["message"])

    def test_the_apt_update_note_is_mapped_by_its_consumer(self):
        # handle_apt_update hands back the raw run output as a payload, so
        # the note is mapped by its only consumer, `_refresh_apt_lists`.
        with (
            patch(
                "appector.actions.running_package_manager", return_value=None
            ),
            patch(
                "appector.helper_client.apt_update",
                return_value=HelperResult(
                    ok=False, message=_RAW, returncode=100
                ),
            ),
        ):
            refreshed, note = actions._refresh_apt_lists()

        self.assertFalse(refreshed)
        self.assertIn(_REASON, note)
        self.assertNotIn("second line", note)

    def test_a_fetch_error_quotes_the_reason_and_says_what_was_kept(self):
        # Screenshot regression: a bare "Err:8 <url>" told the user
        # nothing about the 404 underneath, and looked like every list
        # was lost when only one source failed.
        output = (
            "Err:8 https://ell-shad.github.io/appector stable InRelease\n"
            "  404  Not Found [IP: 185.199.108.153 443]\n"
            "W: Some index files failed to download. They have been "
            "ignored, or old ones used instead.\n"
        )
        with (
            patch(
                "appector.actions.running_package_manager", return_value=None
            ),
            patch(
                "appector.helper_client.apt_update",
                return_value=HelperResult(
                    ok=False, message=output, returncode=100
                ),
            ),
        ):
            refreshed, note = actions._refresh_apt_lists()

        self.assertFalse(refreshed)
        self.assertIn(
            "Err:8 https://ell-shad.github.io/appector stable InRelease",
            note,
        )
        self.assertIn("404", note)
        self.assertIn("Not Found", note)
        self.assertIn("already on disk were kept", note)
        self.assertNotIn("Some index files failed", note)

    def test_a_held_lists_lock_is_named_in_the_note(self):
        with (
            patch(
                "appector.actions.running_package_manager", return_value=None
            ),
            patch(
                "appector.helper_client.apt_update",
                return_value=HelperResult(
                    ok=False,
                    message="E: Could not get lock /var/lib/apt/lists/lock",
                    returncode=100,
                ),
            ),
        ):
            refreshed, note = actions._refresh_apt_lists()

        self.assertFalse(refreshed)
        self.assertIn("Another package manager", note)
        self.assertNotIn("Could not get lock", note)

    def test_a_failed_apt_removal_run_is_mapped(self):
        run = SimpleNamespace(success=False, output=_RAW, returncode=100)
        with (
            self._which_apt(),
            patch(
                "appector.helper._simulate_apt",
                return_value=(0, "Remv demo-pkg", ["demo-pkg"]),
            ),
            patch(
                "appector.helper._critical_apt_gate", return_value=(True, "")
            ),
            patch("appector.helper._run_streaming", return_value=run),
        ):
            result = helper.handle_remove_apt(
                {"packages": ["demo-pkg"], "plan": None, "purge": False}, None
            )

        self.assertFalse(result["ok"])
        self.assertIn(_REASON, result["message"])
        self.assertNotIn("second line", result["message"])


class ResidualPurgeMessageTests(unittest.TestCase):
    """Residual-purge results reach ``on_purge_leftovers_finished`` mapped."""

    def _purge(self, simulation):
        with (
            patch(
                "appector.residual._dpkg_status_map",
                return_value={"my-pkg": "rc"},
            ),
            patch(
                "appector.residual.simulate_leftover_purge",
                return_value=simulation,
            ),
            patch("appector.residual._backup_residual_conffiles"),
        ):
            return residual.purge_leftover_configs(["my-pkg"])

    def test_a_failed_purge_simulation_is_mapped(self):
        success, message = self._purge((False, _RAW, []))

        self.assertFalse(success)
        self.assertIn(_REASON, message)
        self.assertNotIn("second line", message)

    def test_an_unconfirmed_purge_does_not_append_the_raw_plan(self):
        plan_text = "The following packages will be REMOVED:\n  other\nsecond line"
        success, message = self._purge((True, plan_text, ["other"]))

        self.assertFalse(success)
        self.assertIn("did not confirm purging", message)
        self.assertNotIn("REMOVED", message)


if __name__ == "__main__":
    unittest.main()
