"""The real ``prepare_apt_batch_preview`` filtering, with only apt stubbed.

The Xvfb workflow tests hand the window a made-up preview, so they cannot show
that the preview itself refuses what it should. These cases call the real
function and stub exactly one thing: ``simulate_apt_remove_multiple``, i.e. the
``apt -s`` run. Everything else — the policy check, the package-id check, the
confirmation and critical-package and size checks, the plan — runs for real.
"""

import unittest
from unittest.mock import patch

from appector import plans
from appector.actions import (
    app_key,
    prepare_apt_batch_preview,
    prepare_apt_removal,
)
from appector.models import AppEntry
from appector.policy import APT_MAX_REMOVALS
from appector.result import apt_lock_busy_message


def _apt(name, package_id=None, version="1.0"):
    return AppEntry(
        name=name,
        manager="APT",
        source="Ubuntu 24.04",
        package_id=package_id if package_id is not None else name.lower(),
        version=version,
    )


class NoAptAppsTests(unittest.TestCase):
    def test_a_batch_without_apt_is_passed_through_untouched(self):
        snap = AppEntry(
            name="Browser", manager="Snap", source="Snap Store", package_id="browser"
        )

        with patch("appector.actions.simulate_apt_remove_multiple") as simulate:
            preview = prepare_apt_batch_preview([snap])

        simulate.assert_not_called()
        self.assertFalse(preview["has_apt"])
        self.assertTrue(preview["apt_ok"])
        self.assertEqual(preview["preview"], "")
        self.assertEqual(preview["blocked"], [])
        self.assertEqual(preview["blocked_keys"], set())
        self.assertIsNone(preview["plan"])


class BlockedAptAppsTests(unittest.TestCase):
    def test_policy_and_unsafe_ids_are_dropped_before_apt_sees_anything(self):
        blocked = _apt("Bash", "bash")
        unsafe = _apt("Vim Script", "vim; rm -rf /")
        good = _apt("Nano", "nano")

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "The following packages will be REMOVED:\n  nano", ["nano"]),
        ) as simulate:
            preview = prepare_apt_batch_preview([blocked, unsafe, good])

        # apt is only asked about the surviving id.
        self.assertEqual(simulate.call_count, 1)
        self.assertEqual(simulate.call_args.args[0], ["nano"])

        self.assertTrue(preview["has_apt"])
        self.assertTrue(preview["apt_ok"])
        self.assertEqual(
            preview["blocked"],
            [
                ("Bash", "Blocked by safety policy."),
                ("Vim Script", "Unsafe or invalid APT package ID."),
            ],
        )
        self.assertEqual(
            preview["blocked_keys"], {app_key(blocked), app_key(unsafe)}
        )
        self.assertEqual(preview["removed_packages"], ["nano"])
        self.assertIn("Selected APT packages:", preview["preview"])
        self.assertIn("nano", preview["preview"])

        plan = preview["plan"]
        self.assertIsNotNone(plan, "a passing simulation must produce a plan")
        self.assertEqual(plan.action, "batch-remove")
        self.assertEqual(plan.package_ids, ["nano"])
        self.assertEqual(plan.removed_preview, ["nano"])

    def test_a_wholly_blocked_batch_never_runs_apt(self):
        with patch("appector.actions.simulate_apt_remove_multiple") as simulate:
            preview = prepare_apt_batch_preview(
                [_apt("Bash", "bash"), _apt("Vim Script", "vim; rm -rf /")]
            )

        simulate.assert_not_called()
        self.assertTrue(preview["has_apt"])
        self.assertFalse(preview["apt_ok"])
        self.assertEqual(
            [name for name, _reason in preview["blocked"]],
            ["Bash", "Vim Script"],
        )
        self.assertEqual(preview["blocked_keys"], {"APT::bash", "APT::vim; rm -rf /"})
        self.assertIsNone(preview["plan"])

    def test_purge_is_forwarded_to_the_simulation(self):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "", ["nano"]),
        ) as simulate:
            prepare_apt_batch_preview([_apt("Nano", "nano")], purge=True)

        self.assertTrue(simulate.call_args.kwargs.get("purge"))


class SimulationFailureTests(unittest.TestCase):
    def test_a_failed_simulation_blocks_every_valid_app(self):
        apps = [_apt("Nano", "nano"), _apt("Vim", "vim")]

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(False, "E: Could not open lock file", []),
        ):
            preview = prepare_apt_batch_preview(apps)

        self.assertFalse(preview["apt_ok"])
        # ASYNC-1: a lock complaint becomes the shared busy wording
        # instead of raw apt output.
        self.assertEqual(
            preview["preview"],
            apt_lock_busy_message("the APT simulation run"),
        )
        self.assertEqual(
            [reason for _name, reason in preview["blocked"]],
            ["APT simulation failed.", "APT simulation failed."],
        )
        self.assertEqual(preview["blocked_keys"], {app_key(app) for app in apps})
        self.assertIsNone(preview["plan"])

    def test_an_empty_failure_output_still_explains_itself(self):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(False, "", []),
        ):
            preview = prepare_apt_batch_preview([_apt("Nano", "nano")])

        self.assertFalse(preview["apt_ok"])
        self.assertEqual(preview["preview"], "APT simulation failed.")

    def test_failure_output_is_reduced_to_its_error_line(self):
        """ASYNC-1: dialogs get the mapped sentence, never raw stderr."""
        raw = (
            "Reading package lists... Done\n"
            "E: Unable to locate package frobnicator\n"
            "second line must never reach the dialog\n"
        )
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(False, raw, []),
        ):
            preview = prepare_apt_batch_preview([_apt("Nano", "nano")])

        self.assertEqual(
            preview["preview"],
            "APT simulation failed: E: Unable to locate package frobnicator",
        )
        self.assertNotIn("second line", preview["preview"])


class SingleRemovalSimulationFailureTests(unittest.TestCase):
    """ASYNC-1: the single-app preview maps its failure like the batch one."""

    def _failure_message(self, raw):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(False, raw, []),
        ):
            success, message, _plan, _warnings = prepare_apt_removal(
                _apt("Nano", "nano")
            )
        self.assertFalse(success)
        return message

    def test_a_lock_complaint_becomes_the_shared_busy_wording(self):
        raw = (
            "E: Could not open lock file /var/lib/dpkg/lock-frontend\n"
            "noise line must never reach the dialog\n"
        )
        message = self._failure_message(raw)

        self.assertEqual(
            message, apt_lock_busy_message("the APT simulation run")
        )
        self.assertNotIn("noise line", message)

    def test_the_error_line_is_quoted_and_the_rest_dropped(self):
        raw = (
            "E: Unable to locate package nano\n"
            "second line must never reach the dialog\n"
        )
        message = self._failure_message(raw)

        self.assertEqual(
            message, "APT simulation failed: E: Unable to locate package nano"
        )
        self.assertNotIn("second line", message)

    def test_a_package_the_simulation_did_not_confirm_blocks_the_batch(self):
        apps = [_apt("Nano", "nano"), _apt("Vim", "vim")]

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", ["nano"]),
        ):
            preview = prepare_apt_batch_preview(apps)

        self.assertFalse(preview["apt_ok"])
        self.assertIn("APT simulation did not confirm removal for:", preview["preview"])
        self.assertIn("vim", preview["preview"])
        # ASYNC-1: the successful `apt -s` plan is no longer appended as
        # evidence — the curated header and the package list are the whole
        # dialog message.
        self.assertNotIn("simulated", preview["preview"])
        self.assertEqual(
            [reason for _name, reason in preview["blocked"]],
            ["Not confirmed by APT simulation."] * 2,
        )
        self.assertIsNone(preview["plan"])


class SafetyLimitTests(unittest.TestCase):
    def test_a_critical_package_in_the_cascade_blocks_the_batch(self):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", ["nano", "vim", "libsystemd0"]),
        ):
            preview = prepare_apt_batch_preview([_apt("Nano", "nano"), _apt("Vim", "vim")])

        self.assertFalse(preview["apt_ok"])
        self.assertTrue(preview["preview"].startswith("Blocked by safety policy."))
        self.assertIn("libsystemd0", preview["preview"])
        self.assertEqual(
            [reason for _name, reason in preview["blocked"]],
            ["Simulation would remove critical packages."] * 2,
        )
        self.assertEqual(preview["blocked_keys"], {"APT::nano", "APT::vim"})
        self.assertIsNone(preview["plan"])

    def test_a_cascade_over_the_limit_is_a_consent_not_a_dead_end(self):
        removed = ["nano"] + [
            f"package{index}" for index in range(APT_MAX_REMOVALS)
        ]
        self.assertGreater(len(removed), APT_MAX_REMOVALS)

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", removed),
        ):
            preview = prepare_apt_batch_preview([_apt("Nano", "nano")])

        # The preview survives with a warning instead of blocking. The
        # plan stays clean: the consent is the confirm dialog's
        # "Remove anyway" press, not the preview itself.
        self.assertTrue(preview["apt_ok"])
        self.assertTrue(preview["over_cap"])
        self.assertEqual(preview["blocked"], [])
        warning = "\n".join(preview["warnings"])
        self.assertIn(str(len(removed)), warning)
        self.assertIn(str(APT_MAX_REMOVALS), warning)

        plan = preview["plan"]
        self.assertIsNotNone(plan)
        self.assertFalse(plan.cap_override)
        self.assertEqual(plan.removed_preview, removed)

        # Without the bound consent the execution gate refuses; with it
        # (the flag is part of the plan hash) the very same plan passes.
        ok, message = plans.check_apt_removal_plan(plan, ["nano"], removed)
        self.assertFalse(ok)
        self.assertIn("safety limit", message)

        plan.allow_over_cap()
        ok, message = plans.check_apt_removal_plan(plan, ["nano"], removed)
        self.assertTrue(ok, message)

    def test_marking_more_apps_than_the_limit_needs_the_same_consent(self):
        apps = [
            _apt(f"App{index}", f"pkg{index}")
            for index in range(APT_MAX_REMOVALS + 1)
        ]
        removed = [f"pkg{index}" for index in range(APT_MAX_REMOVALS + 1)]

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", removed),
        ):
            preview = prepare_apt_batch_preview(apps)

        self.assertTrue(preview["apt_ok"])
        self.assertTrue(preview["over_cap"])
        self.assertEqual(preview["blocked"], [])
        self.assertFalse(preview["plan"].cap_override)

    def test_a_single_removal_over_the_limit_warns_and_needs_consent(self):
        removed = ["nano"] + [
            f"package{index}" for index in range(APT_MAX_REMOVALS)
        ]

        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", removed),
        ):
            success, message, plan, warnings = prepare_apt_removal(
                _apt("Nano", "nano")
            )

        self.assertTrue(success, message)
        self.assertIn("safety limit", warnings)
        self.assertFalse(plan.cap_override)

        ok, _message = plans.check_apt_removal_plan(plan, ["nano"], removed)
        self.assertFalse(ok)

        plan.allow_over_cap()
        ok, message = plans.check_apt_removal_plan(plan, ["nano"], removed)
        self.assertTrue(ok, message)


class CascadeFormattingTests(unittest.TestCase):
    def test_extra_packages_are_listed_separately_from_the_selection(self):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", ["nano", "libnano-common"]),
        ):
            preview = prepare_apt_batch_preview([_apt("Nano", "nano")])

        self.assertTrue(preview["apt_ok"])
        self.assertIn("Additional packages that will also be removed:", preview["preview"])
        self.assertIn("libnano-common", preview["preview"])
        self.assertIn("Total packages to remove: 2", preview["preview"])
        self.assertEqual(
            preview["plan"].removed_preview, ["nano", "libnano-common"]
        )

    def test_architecture_qualified_ids_match_their_base_name(self):
        with patch(
            "appector.actions.simulate_apt_remove_multiple",
            return_value=(True, "simulated", ["nano:amd64"]),
        ) as simulate:
            preview = prepare_apt_batch_preview([_apt("Nano", "nano:amd64")])

        self.assertEqual(simulate.call_args.args[0], ["nano:amd64"])
        self.assertTrue(
            preview["apt_ok"],
            "a :arch suffix must not look like an unconfirmed removal",
        )
        self.assertEqual(preview["plan"].package_ids, ["nano:amd64"])


if __name__ == "__main__":
    unittest.main()
