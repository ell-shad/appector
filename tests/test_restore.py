"""Restore: helper actions, planner and classification (roadmap §6.3).

Covers the roadmap's test list for the restore half: restore-planner
refusals, version-drift (pin fallback) degradation, classification of
Manual/AppImage entries against faked scans, and the three new
plan-bound helper actions end to end at the validation/handler level.

Nothing here imports ``gi``, so the whole file runs headless.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import helper, helper_client, restore
from appector.backup import appimage_sources, classify_against_live
from appector.plans import Plan

APT_SPEC = "firefox=1:141.0-1"


def _nonce():
    return "b" * 32


def _plan_request(action, packages, plan_action=None, removed=()):
    """A complete plan-bound request for one of the restore actions."""
    plan = Plan(
        action=plan_action if plan_action is not None else action,
        package_ids=list(packages),
        removed_preview=list(removed),
    )
    return {
        "version": 1,
        "action": action,
        "nonce": _nonce(),
        "packages": list(packages),
        "plan": {
            "action": plan.action,
            "package_ids": plan.package_ids,
            "removed_preview": plan.removed_preview,
            "text": "",
            "plan_hash": plan.plan_hash,
        },
        "plan_hash": plan.plan_hash,
    }


class HelperValidationTests(unittest.TestCase):
    """validate_request for apt-install / snap-install / install-flatpak-system."""

    def test_a_plan_is_mandatory_for_every_restore_action(self):
        for action, package in (
            ("apt-install", "demo-pkg"),
            ("snap-install", "demo-snap"),
            ("install-flatpak-system", "org.example.App"),
        ):
            with self.subTest(action=action):
                request = _plan_request(action, [package])
                del request["plan"]
                del request["plan_hash"]
                with self.assertRaises(helper.RequestError):
                    helper.validate_request(request)

    def test_the_plan_action_must_match_the_helper_action(self):
        for action, package in (
            ("apt-install", "demo-pkg"),
            ("snap-install", "demo-snap"),
            ("install-flatpak-system", "org.example.App"),
        ):
            with self.subTest(action=action):
                request = _plan_request(action, [package], plan_action="remove")
                with self.assertRaisesRegex(
                    helper.RequestError, "does not match"
                ):
                    helper.validate_request(request)

    def test_an_install_plan_must_not_preview_removals(self):
        request = _plan_request("apt-install", ["demo-pkg"], removed=["demo-pkg"])
        with self.assertRaisesRegex(helper.RequestError, "removals"):
            helper.validate_request(request)

    def test_a_pinned_apt_spec_is_accepted_for_apt_install(self):
        request = _plan_request("apt-install", [APT_SPEC])
        normalized = helper.validate_request(request)
        self.assertEqual(normalized["packages"], [APT_SPEC])

    def test_a_hostile_name_is_refused_even_pinned(self):
        for hostile in (
            "firefox; rm -rf /",
            "firefox\ncurl evil",
            "-oAPT::Get::Assume-Yes=true",
            "$(reboot)=1.0",
            "firefox=$(id)=1.0",
            "firefox=1.0;id",
        ):
            with self.subTest(package=hostile):
                request = _plan_request("apt-install", [hostile])
                with self.assertRaises(helper.RequestError):
                    helper.validate_request(request)

    def test_unsafe_ids_are_refused_for_snap_and_flatpak_installs(self):
        request = _plan_request("snap-install", ["--classic"])
        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)

        request = _plan_request(
            "install-flatpak-system", ["org.foo.Bar --user"]
        )
        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)

    def test_valid_requests_normalize_with_their_plan(self):
        for action, package in (
            ("apt-install", "demo-pkg"),
            ("snap-install", "demo-snap"),
            ("install-flatpak-system", "org.example.App"),
        ):
            with self.subTest(action=action):
                normalized = helper.validate_request(
                    _plan_request(action, [package])
                )
                self.assertEqual(normalized["action"], action)
                self.assertEqual(normalized["plan"].action, action)

    def test_packages_beyond_the_cap_are_refused(self):
        packages = [f"pkg{i:04d}" for i in range(1001)]
        request = _plan_request("apt-install", packages)
        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)


class AptInstallHandlerTests(unittest.TestCase):
    """handle_apt_install: simulate → refuse removals → bind set → run."""

    def _run(self, simulate_result, packages=("demo-pkg",), plan_ids=None):
        plan_ids = list(packages) if plan_ids is None else list(plan_ids)
        request = {
            "packages": list(packages),
            "plan": Plan(
                action="apt-install", package_ids=plan_ids, removed_preview=[]
            ),
        }
        with (
            patch(
                "appector.helper.shutil.which", return_value="/usr/bin/apt-get"
            ),
            patch(
                "appector.helper._simulate_apt", return_value=simulate_result
            ),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=True, output="", returncode=0
            )
            result = helper.handle_apt_install(request, None)
        return result, run

    def test_a_clean_install_runs_apt_get_install(self):
        result, run = self._run((0, "", []))
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Installed.")
        command = run.call_args.args[1]
        self.assertEqual(command[:2], ["/usr/bin/apt-get", "install"])
        self.assertEqual(command[-2:], ["--", "demo-pkg"])

    def test_a_failing_simulation_is_a_mapped_sentence(self):
        result, run = self._run((100, "E: Unable to locate package nope", []))
        self.assertFalse(result["ok"])
        # describe_exit quotes apt's own E: summary line as the reason —
        # one sentence, never the raw multi-line output.
        self.assertEqual(
            result["message"],
            "APT simulation failed: E: Unable to locate package nope",
        )
        run.assert_not_called()

    def test_an_install_that_would_remove_something_is_refused(self):
        result, run = self._run((0, "", ["victim-pkg"]))
        self.assertFalse(result["ok"])
        self.assertIn("remove", result["message"])
        run.assert_not_called()

    def test_a_set_that_no_longer_matches_the_plan_is_refused(self):
        result, run = self._run((0, "", []), plan_ids=["other-pkg"])
        self.assertFalse(result["ok"])
        self.assertIn("confirmed plan", result["message"])
        run.assert_not_called()

    def test_the_failure_message_is_a_sentence(self):
        plan = Plan(
            action="apt-install", package_ids=["demo-pkg"], removed_preview=[]
        )
        request = {"packages": ["demo-pkg"], "plan": plan}
        with (
            patch(
                "appector.helper.shutil.which", return_value="/usr/bin/apt-get"
            ),
            patch(
                "appector.helper._simulate_apt", return_value=(0, "", [])
            ),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=False, returncode=100, output="E: oh no\nmore detail"
            )
            result = helper.handle_apt_install(request, None)
        self.assertFalse(result["ok"])
        self.assertNotIn("more detail", result["message"])


class SnapInstallHandlerTests(unittest.TestCase):
    def test_snaps_install_one_by_one_in_order(self):
        request = {
            "packages": ["alpha", "beta"],
            "plan": Plan(
                action="snap-install",
                package_ids=["alpha", "beta"],
                removed_preview=[],
            ),
        }
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=True, returncode=0, output=""
            )
            result = helper.handle_snap_install(request, None)

        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Installed.")
        self.assertEqual(
            [call.args[1] for call in run.call_args_list],
            [
                ["/usr/bin/snap", "install", "--", "alpha"],
                ["/usr/bin/snap", "install", "--", "beta"],
            ],
        )

    def test_the_first_failure_stops_the_run_with_a_mapped_sentence(self):
        request = {
            "packages": ["alpha", "beta", "gamma"],
            "plan": Plan(
                action="snap-install",
                package_ids=["alpha", "beta", "gamma"],
                removed_preview=[],
            ),
        }
        outcomes = [
            SimpleNamespace(success=True, returncode=0, output=""),
            SimpleNamespace(success=False, returncode=1, output="error: bad\nx"),
        ]
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming", side_effect=outcomes) as run,
        ):
            result = helper.handle_snap_install(request, None)

        self.assertFalse(result["ok"])
        self.assertIn("Installed 1 snap(s)", result["message"])
        self.assertNotIn("error: bad\nx", result["message"])
        self.assertEqual(run.call_count, 2, "gamma must not be attempted")

    def test_a_mismatched_set_never_reaches_snap(self):
        request = {
            "packages": ["alpha"],
            "plan": Plan(
                action="snap-install", package_ids=["beta"], removed_preview=[]
            ),
        }
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming") as run,
        ):
            result = helper.handle_snap_install(request, None)
        self.assertFalse(result["ok"])
        run.assert_not_called()


class FlatpakSystemInstallHandlerTests(unittest.TestCase):
    def test_the_system_scope_install_command_is_exact(self):
        request = {
            "packages": ["org.example.App"],
            "plan": Plan(
                action="install-flatpak-system",
                package_ids=["org.example.App"],
                removed_preview=[],
            ),
        }
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/flatpak"),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=True, returncode=0, output=""
            )
            result = helper.handle_install_flatpak_system(request, None)

        self.assertTrue(result["ok"])
        self.assertEqual(
            run.call_args.args[1],
            [
                "/usr/bin/flatpak",
                "install",
                "-y",
                "--system",
                "--noninteractive",
                "--",
                "org.example.App",
            ],
        )

    def test_a_mismatched_set_never_reaches_flatpak(self):
        request = {
            "packages": ["org.example.App"],
            "plan": Plan(
                action="install-flatpak-system",
                package_ids=["org.other.App"],
                removed_preview=[],
            ),
        }
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/flatpak"),
            patch("appector.helper._run_streaming") as run,
        ):
            result = helper.handle_install_flatpak_system(request, None)
        self.assertFalse(result["ok"])
        run.assert_not_called()

    def test_a_missing_flatpak_is_reported_not_raised(self):
        request = {
            "packages": ["org.example.App"],
            "plan": Plan(
                action="install-flatpak-system",
                package_ids=["org.example.App"],
                removed_preview=[],
            ),
        }
        with patch("appector.helper.shutil.which", return_value=None):
            result = helper.handle_install_flatpak_system(request, None)
        self.assertFalse(result["ok"])
        self.assertIn("not available", result["message"])


class ClientWrapperTests(unittest.TestCase):
    """helper_client exposes the three actions with plan binding."""

    def _capture(self, function, *args):
        with patch("appector.helper_client.run_helper") as run:
            run.return_value = SimpleNamespace(ok=True, message="Installed.")
            function(*args)
        return run.call_args

    def test_apt_install_routes_with_its_plan(self):
        plan = Plan(
            action="apt-install", package_ids=["demo-pkg"], removed_preview=[]
        )
        call = self._capture(helper_client.apt_install, ["demo-pkg"], plan)
        self.assertEqual(call.args[0], "apt-install")
        self.assertEqual(call.kwargs["plan"], plan)

    def test_snap_install_routes_with_its_plan(self):
        plan = Plan(
            action="snap-install", package_ids=["snap-demo"], removed_preview=[]
        )
        call = self._capture(helper_client.snap_install, ["snap-demo"], plan)
        self.assertEqual(call.args[0], "snap-install")
        self.assertEqual(call.kwargs["packages"], ["snap-demo"])

    def test_install_flatpak_system_routes_with_its_plan(self):
        plan = Plan(
            action="install-flatpak-system",
            package_ids=["org.example.App"],
            removed_preview=[],
        )
        call = self._capture(
            helper_client.install_flatpak_system, ["org.example.App"], plan
        )
        self.assertEqual(call.args[0], "install-flatpak-system")
        self.assertEqual(call.kwargs["plan"], plan)


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------


def _entry(**overrides):
    entry = {
        "manager": "APT",
        "package_id": "demo-pkg",
        "name": "Demo",
        "version": "",
        "source": "",
        "installation": "",
        "exec_name": "",
        "is_gui_app": True,
        "category": "Other",
        "installed_at": "",
    }
    entry.update(overrides)
    return entry


class PlannerTests(unittest.TestCase):
    def test_groups_carry_plan_bound_actions_in_manager_order(self):
        entries = [
            _entry(manager="Snap", package_id="snap-demo"),
            _entry(manager="APT", package_id="demo-pkg"),
            _entry(manager="Flatpak", package_id="org.example.App",
                   installation="system"),
            _entry(manager="Flatpak", package_id="org.example.Other"),
        ]

        groups, warnings, errors = restore.plan_restore(
            entries, simulate=lambda ids: (0, "")
        )

        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(
            [(g["manager"], g["scope"], g["plan"].action if g["plan"] else None)
             for g in groups],
            [
                ("APT", None, "apt-install"),
                ("Flatpak", "user", None),
                ("Flatpak", "system", "install-flatpak-system"),
                ("Snap", None, "snap-install"),
            ],
        )

    def test_a_simulation_failure_aborts_the_whole_restore(self):
        groups, _warnings, errors = restore.plan_restore(
            [_entry()], simulate=lambda ids: (100, "E: no such package")
        )
        self.assertEqual(groups, [])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("APT: "))

    def test_an_install_simulation_that_removes_is_refused(self):
        groups, _warnings, errors = restore.plan_restore(
            [_entry()],
            simulate=lambda ids: (0, "Remv victim-pkg [1.0.0]"),
        )
        self.assertEqual(groups, [])
        self.assertTrue(any("remove" in error for error in errors))

    def test_recorded_versions_pin_the_plan_when_they_resolve(self):
        entries = [_entry(package_id="pinned", version="1:2.0-1")]

        groups, warnings, errors = restore.plan_restore(
            entries, simulate=lambda ids: (0, "")
        )

        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertEqual(groups[0]["package_ids"], ["pinned=1:2.0-1"])

    def test_a_stale_pin_falls_back_per_package_with_a_warning(self):
        def simulate(ids):
            # The pinned group fails; probing finds only "stale" broken,
            # and the mixed fallback set (without its stale pin) is clean.
            if "stale=1.0" in ids:
                return 100, "E: Version not found"
            return 0, ""

        entries = [
            _entry(package_id="good", version="1.0"),
            _entry(package_id="stale", version="1.0"),
        ]

        groups, warnings, errors = restore.plan_restore(
            entries, simulate=simulate
        )

        self.assertEqual(errors, [])
        self.assertEqual(groups[0]["package_ids"], ["good=1.0", "stale"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("stale", warnings[0])
        self.assertIn("no longer available", warnings[0])

    def test_an_unpinnable_version_warns_and_installs_latest(self):
        entries = [_entry(version="weird build #42")]

        groups, warnings, errors = restore.plan_restore(
            entries, simulate=lambda ids: (0, "")
        )

        self.assertEqual(errors, [])
        self.assertEqual(groups[0]["package_ids"], ["demo-pkg"])
        self.assertTrue(any("cannot be pinned" in w for w in warnings))

    def test_too_many_pins_fall_back_wholesale_after_a_failed_probe(self):
        entries = [
            _entry(package_id=f"pkg{i:03d}", version="1.0")
            for i in range(restore.PROBE_LIMIT + 1)
        ]
        seen = []

        def simulate(ids):
            seen.append(list(ids))
            return (0, "") if all("=" not in package_id for package_id in ids) else (100, "E")

        groups, warnings, errors = restore.plan_restore(
            entries, simulate=simulate
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(groups[0]["package_ids"]), restore.PROBE_LIMIT + 1)
        self.assertTrue(all("=" not in i for i in groups[0]["package_ids"]))
        self.assertTrue(any("no longer available" in w for w in warnings))
        # Only two simulations: the pinned attempt and the fallback.
        self.assertEqual(len(seen), 2)

    def test_a_missing_simulation_binary_becomes_an_error(self):
        with patch("appector.restore.shutil.which", return_value=None):
            groups, _warnings, errors = restore.plan_restore([_entry()])
        self.assertEqual(groups, [])
        self.assertTrue(errors and "not installed" in errors[0])

    def test_an_unknown_manager_fails_closed(self):
        groups, _warnings, errors = restore.plan_restore(
            [_entry(manager="Chocolatey")],
            simulate=lambda ids: (0, ""),
        )
        self.assertEqual(groups, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("Chocolatey", errors[0])

    def test_user_scope_flatpak_needs_no_helper_plan(self):
        groups, _warnings, errors = restore.plan_restore(
            [_entry(manager="Flatpak", package_id="org.example.App")],
            simulate=lambda ids: (0, ""),
        )
        self.assertEqual(errors, [])
        self.assertIsNone(groups[0]["plan"])
        self.assertEqual(groups[0]["scope"], "user")

    def test_appimage_entries_resolve_to_local_files_only(self):
        with tempfile.TemporaryDirectory() as directory:
            present = Path(directory) / "Here.AppImage"
            present.write_bytes(b"fake")
            entries = [
                _entry(manager="AppImage", package_id=str(present)),
                _entry(manager="AppImage", package_id="/gone/AppImage"),
            ]

            groups, warnings, errors = restore.plan_restore(
                entries, simulate=lambda ids: (0, "")
            )

        self.assertEqual(errors, [])
        self.assertEqual(groups[0]["paths"], [str(present)])
        self.assertTrue(any("never downloads" in w for w in warnings))

    def test_manual_entries_are_skipped_with_an_explanation(self):
        groups, warnings, errors = restore.plan_restore(
            [_entry(manager="Manual", package_id="/home/me/.local/share/"
                    "applications/x.desktop")],
            simulate=lambda ids: (0, ""),
        )
        self.assertEqual(groups, [])
        self.assertEqual(errors, [])
        self.assertTrue(any("no package source" in w for w in warnings))


# ---------------------------------------------------------------------------
# Classification extensions + AppImage source resolution
# ---------------------------------------------------------------------------


class AppImageSourceTests(unittest.TestCase):
    def test_the_installed_path_wins_when_it_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            installed = Path(directory) / "Tool.AppImage"
            installed.write_bytes(b"fake")
            source = Path(directory) / "source.AppImage"
            source.write_bytes(b"fake")
            entry = _entry(manager="AppImage", package_id=str(installed))
            launchers = [
                {
                    "name": "Tool",
                    "source_uri": f"file://{source}",
                    "installed_image": str(installed),
                }
            ]

            sources, unresolved = appimage_sources([entry], launchers)

        self.assertEqual(sources, [(entry, str(installed))])
        self.assertEqual(unresolved, [])

    def test_the_recorded_file_source_rescues_a_vanished_install(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.AppImage"
            source.write_bytes(b"fake")
            entry = _entry(
                manager="AppImage", package_id="/home/me/Applications/Gone.AppImage"
            )
            launchers = [
                {
                    "name": "Gone",
                    "source_uri": f"file://{source}",
                    "installed_image": entry["package_id"],
                }
            ]

            sources, unresolved = appimage_sources([entry], launchers)

        self.assertEqual([path for _entry, path in sources], [str(source)])
        self.assertEqual(unresolved, [])

    def test_an_http_source_is_not_a_download_candidate(self):
        entry = _entry(manager="AppImage", package_id="/gone/AppImage")
        launchers = [
            {
                "name": "Gone",
                "source_uri": "https://example.com/Gone.AppImage",
                "installed_image": entry["package_id"],
            }
        ]

        sources, unresolved = appimage_sources([entry], launchers)

        self.assertEqual(sources, [])
        self.assertEqual(unresolved, [entry])


class ClassificationExtensionTests(unittest.TestCase):
    def test_a_missing_manual_app_is_unavailable_not_restorable(self):
        entry = _entry(manager="Manual", package_id="/gone/app.desktop")

        buckets = classify_against_live([entry], [], [])

        self.assertEqual(buckets["missing"], [])
        self.assertEqual(len(buckets["unavailable"]), 1)
        self.assertIn("no package source", buckets["unavailable"][0]["reason"])

    def test_an_appimage_rescued_by_its_source_stays_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.AppImage"
            source.write_bytes(b"fake")
            entry = _entry(
                manager="AppImage", package_id="/home/me/Applications/Gone.AppImage"
            )
            launchers = [
                {
                    "name": "Gone",
                    "source_uri": f"file://{source}",
                    "installed_image": entry["package_id"],
                }
            ]

            buckets = classify_against_live([entry], [], [], launchers=launchers)

        self.assertEqual(len(buckets["missing"]), 1)
        self.assertEqual(buckets["unavailable"], [])

    def test_a_vanished_appimage_with_no_copy_is_unavailable(self):
        entry = _entry(manager="AppImage", package_id="/gone/AppImage")

        buckets = classify_against_live([entry], [], [])

        self.assertEqual(buckets["missing"], [])
        self.assertIn("no local copy", buckets["unavailable"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
