"""Safety-gate tests with mutation-style checks (ground rule 2).

Each test verifies a gate introduced or changed by the review remediation,
in the disabling form: patch the gate away and the *same* test must fail.
The mutation runs are done here explicitly (patch the guard to a no-op and
assert the operation would have proceeded) so a regression in the test
itself is visible.
"""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import actions, plans, policy
from appector.plans import Plan
from appector.result import apt_lock_busy_message


def _app(manager="APT", package_id="demo-pkg", **extra):
    namespace = SimpleNamespace(
        manager=manager, package_id=package_id, name=package_id, **extra
    )
    return namespace


class AptRemovalPlanBindingTests(unittest.TestCase):
    """S4: execute_apt_removal must refuse to run without / against the plan."""

    def setUp(self):
        # These tests stub the helper and the simulation but exercise the
        # real execution path, which consults the live UX-1 probe; pin it
        # to "quiet system" so a genuinely running apt on the test
        # machine cannot flip the outcome.
        patcher = patch(
            "appector.actions.running_package_manager", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, plan, simulated_removed):
        from appector.helper_client import HelperResult

        fake = HelperResult(ok=True, message="Removed.")
        with (
            patch("appector.actions.simulate_apt_remove_multiple") as simulate,
            patch("appector.actions.helper_client.remove_apt",
                  return_value=fake) as run,
            patch("appector.actions._log_action"),
        ):
            simulate.return_value = (True, "Purg demo-pkg", simulated_removed)
            success, message = actions.execute_apt_removal(
                _app(), plan=plan
            )
        return success, message, run

    def test_execution_without_plan_is_refused(self):
        success, message, run = self._run(None, ["demo-pkg"])
        self.assertFalse(success)
        self.assertIn("plan", message.lower())
        run.assert_not_called()

    def test_execution_with_matching_plan_runs(self):
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg"])
        success, _message, run = self._run(plan, ["demo-pkg"])
        self.assertTrue(success)
        run.assert_called()

    def test_re_simulation_grown_by_one_package_is_refused(self):
        """S4 acceptance: the re-simulation grew by one package -> refuse."""
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg"])
        success, message, run = self._run(plan, ["demo-pkg", "extra-pkg"])
        self.assertFalse(success)
        self.assertIn("extra-pkg", message)
        run.assert_not_called()

    def test_critical_package_in_re_simulation_is_refused(self):
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg", "sudo"])
        # The plan itself contains a critical package; the shared gate
        # must refuse even though the plan was built by prepare code.
        success, message, run = self._run(plan, ["demo-pkg", "sudo"])
        self.assertFalse(success)
        self.assertIn("critical", message.lower())
        run.assert_not_called()

    def test_over_cap_cascade_without_consent_is_refused(self):
        """The count cap holds until the destructive press binds consent."""
        removed = ["demo-pkg"] + [
            f"pkg{index}" for index in range(policy.APT_MAX_REMOVALS)
        ]
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=list(removed))
        self.assertFalse(plan.cap_override)

        success, message, run = self._run(plan, removed)
        self.assertFalse(success)
        self.assertIn("safety limit", message)
        run.assert_not_called()

    def test_the_bound_consent_lets_the_over_cap_cascade_run(self):
        removed = ["demo-pkg"] + [
            f"pkg{index}" for index in range(policy.APT_MAX_REMOVALS)
        ]
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=list(removed))
        plan.allow_over_cap()

        success, message, run = self._run(plan, removed)
        self.assertTrue(success, message)
        run.assert_called_once()
        # The same over-cap plan — flag inside the hash — reached the
        # privileged helper, which re-validates it as root.
        self.assertTrue(run.call_args.kwargs.get("plan").cap_override)

    def test_the_consent_never_lifts_the_critical_rule(self):
        removed = ["demo-pkg", "sudo"] + [
            f"pkg{index}" for index in range(policy.APT_MAX_REMOVALS)
        ]
        plan = Plan(action="remove", package_ids=["demo-pkg"],
                    removed_preview=list(removed))
        plan.allow_over_cap()

        success, message, run = self._run(plan, removed)
        self.assertFalse(success)
        # The critical rule is checked before the count cap, so the
        # refusal is the critical one — consent lifts neither.
        self.assertIn("critical", message.lower())
        run.assert_not_called()

    def test_allow_over_cap_is_bound_by_the_plan_hash(self):
        clean = Plan(action="remove", package_ids=["demo-pkg"],
                     removed_preview=["demo-pkg"])
        consented = Plan(action="remove", package_ids=["demo-pkg"],
                         removed_preview=["demo-pkg"])
        consented.allow_over_cap()

        self.assertNotEqual(clean.plan_hash, consented.plan_hash)
        # The root side re-derives the hash from the payload, so a plan
        # rebuilt with the flag must reproduce the client's hash exactly.
        rebuilt = Plan(action="remove", package_ids=["demo-pkg"],
                       removed_preview=["demo-pkg"], cap_override=True)
        self.assertEqual(rebuilt.plan_hash, consented.plan_hash)

    def test_mutation_disabled_gate_would_have_run(self):
        """Ground rule 2: with the gate disabled, execution proceeds.

        This documents the failure mode the gate prevents: patching
        `check_apt_removal_plan` to always pass lets an unplaned removal
        through.
        """
        from appector.helper_client import HelperResult

        fake = HelperResult(ok=True, message="Removed.")
        with patch(
            "appector.actions.check_apt_removal_plan",
            return_value=(True, ""),
        ):
            with (
                patch("appector.actions.simulate_apt_remove_multiple") as simulate,
                patch("appector.actions.helper_client.remove_apt",
                      return_value=fake) as run,
                patch("appector.actions._log_action"),
            ):
                simulate.return_value = (True, "Remv demo-pkg", ["demo-pkg"])
                success, _message = actions.execute_apt_removal(
                    _app(), plan=None
                )
        self.assertTrue(success, "disabled gate must let the removal run")
        run.assert_called()


class AutoremovePlanTests(unittest.TestCase):
    """S4: autoremove gets the shared gate (it previously had none)."""

    def test_autoremove_without_plan_is_refused(self):
        with (
            patch("appector.actions._run_command_raw") as raw,
            patch("appector.actions._log_action"),
        ):
            raw.return_value = (0, "Remv leaf-pkg")
            success, message = actions.execute_apt_autoremove(plan=None)
        self.assertFalse(success)
        self.assertIn("plan", message.lower())

    def test_autoremove_with_critical_package_is_blocked(self):
        plan = Plan(action="autoremove", removed_preview=["sudo"])
        with (
            patch("appector.actions._run_command_raw") as raw,
            patch("appector.actions._log_action"),
        ):
            raw.return_value = (0, "Remv sudo")
            success, message = actions.execute_apt_autoremove(plan=plan)
        self.assertFalse(success)
        self.assertIn("critical", message.lower())

    def test_autoremove_grown_simulation_is_refused(self):
        plan = Plan(action="autoremove", removed_preview=["leaf-a"])
        with (
            patch("appector.actions._run_command_raw") as raw,
            patch("appector.actions._log_action"),
        ):
            raw.return_value = (0, "Remv leaf-a\nRemv surprise")
            success, message = actions.execute_apt_autoremove(plan=plan)
        self.assertFalse(success)
        self.assertIn("surprise", message)

    def test_autoremove_simulation_failure_is_mapped_not_appended(self):
        """ASYNC-1: the blocked-autoremove message never carries raw apt output."""
        plan = Plan(action="autoremove", removed_preview=["leaf-a"])
        raw_output = (
            "E: Could not get lock /var/lib/dpkg/lock-frontend (apt)\n"
            "noise line must never reach the dialog\n"
        )
        with (
            patch("appector.actions._run_command_raw") as raw,
            patch("appector.actions._log_action"),
            patch(
                "appector.actions.shutil.which",
                return_value="/usr/bin/apt-get",
            ),
        ):
            raw.return_value = (100, raw_output)
            success, message = actions.execute_apt_autoremove(plan=plan)
        self.assertFalse(success)
        self.assertEqual(
            message, apt_lock_busy_message("the Autoremove simulation run")
        )
        self.assertNotIn("noise line", message)


class UpgradeRemovesNothingTests(unittest.TestCase):
    """S4: an update transaction must contain no Remv lines."""

    def test_upgrade_with_removals_is_refused(self):
        ok, message = plans.check_apt_upgrade_plan(["important-lib"])
        self.assertFalse(ok)
        self.assertIn("important-lib", message)

    def test_clean_upgrade_passes(self):
        ok, message = plans.check_apt_upgrade_plan([])
        self.assertTrue(ok)


class BatchAptPlanTests(unittest.TestCase):
    """S4: batch APT removal is bound to the preview plan."""

    def _batch(self, apt_plan, simulated_removed):
        from appector.helper_client import HelperResult

        fake = HelperResult(ok=True, message="Removed.")
        app = _app(package_id="demo-pkg")
        with (
            patch("appector.actions.simulate_apt_remove_multiple") as simulate,
            patch("appector.actions.helper_client.remove_apt",
                  return_value=fake) as remove,
            patch("appector.actions._log_action"),
        ):
            simulate.return_value = (True, "Remv demo-pkg", simulated_removed)
            results, _summary = actions.execute_batch_removal(
                [app], apt_plan=apt_plan
            )
        return results[0], remove

    def test_batch_without_plan_fails_apt_group_only(self):
        (_app_obj, success, message), remove = self._batch(None, ["demo-pkg"])
        self.assertFalse(success)
        self.assertIn("plan", message.lower())
        remove.assert_not_called()

    def test_batch_with_grown_simulation_fails(self):
        plan = Plan(action="batch-remove", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg"])
        (_app_obj, success, message), remove = self._batch(
            plan, ["demo-pkg", "extra"]
        )
        self.assertFalse(success)
        self.assertIn("extra", message)
        remove.assert_not_called()

    def _run(self, apps, purge, apt_plan):
        from appector.helper_client import HelperResult

        fake = HelperResult(ok=True, message="Removed.")
        with (
            patch("appector.actions.simulate_apt_remove_multiple") as simulate,
            patch("appector.actions.helper_client.remove_apt",
                  return_value=fake) as remove,
            patch("appector.actions._log_action"),
            patch("appector.actions.running_package_manager",
                  return_value=None),
        ):
            simulate.return_value = (
                True,
                "Remv " + " ".join(
                    getattr(app, "package_id", "") for app in apps
                ),
                [getattr(app, "package_id", "") for app in apps],
            )
            results, summary = actions.execute_batch_removal(
                apps, purge=purge, apt_plan=apt_plan
            )
        return results, summary, remove

    def test_batch_purge_plan_with_purge_flag_reaches_the_helper(self):
        # The consent-time rebind (removal.py) produces exactly this
        # pair; without it every app failed the check below before the
        # helper was ever asked.
        plan = Plan(action="batch-purge", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg"])
        results, _summary, remove = self._run(
            [_app()], purge=True, apt_plan=plan
        )
        remove.assert_called_once()
        self.assertTrue(results[0][1])

    def test_batch_remove_plan_with_purge_flag_is_still_refused(self):
        # The safety check itself stays: only the UI's consent-time
        # rebind may change the plan's operation, never the executor.
        plan = Plan(action="batch-remove", package_ids=["demo-pkg"],
                    removed_preview=["demo-pkg"])
        results, _summary, remove = self._run(
            [_app()], purge=True, apt_plan=plan
        )
        remove.assert_not_called()
        _app_obj, success, message = results[0]
        self.assertFalse(success)
        self.assertIn("does not match", message)

    def test_per_package_events_split_the_group_results(self):
        from appector.helper_client import HelperResult

        plan = Plan(action="batch-remove", package_ids=["pkg-a", "pkg-b"],
                    removed_preview=["pkg-a", "pkg-b"])
        fake = HelperResult(
            ok=False,
            message="1 of 2 package(s) could not be removed: pkg-b.",
            events=[
                {"type": "package", "package": "pkg-a", "ok": True,
                 "message": "Removed."},
                {"type": "package", "package": "pkg-b", "ok": False,
                 "message": "APT removal failed: E: pkg-b is held"},
            ],
        )
        apps = [_app(package_id="pkg-a"), _app(package_id="pkg-b")]
        with (
            patch("appector.actions.simulate_apt_remove_multiple") as simulate,
            patch("appector.actions.helper_client.remove_apt",
                  return_value=fake),
            patch("appector.actions._log_action"),
            patch("appector.actions.running_package_manager",
                  return_value=None),
        ):
            simulate.return_value = (
                True, "Remv pkg-a pkg-b", ["pkg-a", "pkg-b"]
            )
            results, summary = actions.execute_batch_removal(
                apps, apt_plan=plan
            )

        by_name = {app.name: (ok, message) for app, ok, message in results}
        self.assertTrue(by_name["pkg-a"][0])
        self.assertEqual(by_name["pkg-a"][1], "Removed.")
        self.assertFalse(by_name["pkg-b"][0])
        self.assertIn("pkg-b is held", by_name["pkg-b"][1])
        self.assertEqual(summary, "1 removed, 1 failed.")


class BatchOutputStreamingTests(unittest.TestCase):
    """The batch dialog streams the privileged runs live.

    Every other long-running flow passes an output_callback; batch used to
    pass None, so the dialog sat silent for a whole apt transaction.
    """

    def test_output_callback_reaches_every_privileged_helper_call(self):
        from appector.helper_client import HelperResult

        lines = []
        plan = Plan(
            action="batch-remove", package_ids=["demo-pkg"],
            removed_preview=["demo-pkg"],
        )
        apps = [
            _app(package_id="demo-pkg"),
            _app(manager="Snap", package_id="demo-snap"),
            _app(
                manager="Flatpak",
                package_id="org.example.App",
                installation="system",
            ),
        ]
        fake = HelperResult(ok=True, message="Removed.")
        with (
            patch("appector.actions.simulate_apt_remove_multiple") as simulate,
            patch("appector.actions.helper_client.remove_apt",
                  return_value=fake) as remove_apt,
            patch("appector.actions.helper_client.remove_snap",
                  return_value=fake) as remove_snap,
            patch("appector.actions.helper_client.remove_flatpak_system",
                  return_value=fake) as remove_flatpak,
            patch("appector.actions.running_package_manager",
                  return_value=None),
            patch("appector.actions._log_action"),
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: {
                    "snap": "/usr/bin/snap",
                    "flatpak": "/usr/bin/flatpak",
                    "apt-get": "/usr/bin/apt-get",
                }.get(name),
            ),
        ):
            simulate.return_value = (True, "Remv demo-pkg", ["demo-pkg"])
            results, _summary = actions.execute_batch_removal(
                apps, apt_plan=plan, output_callback=lines.append
            )

        self.assertTrue(all(success for _app_obj, success, _m in results))
        for helper_call in (remove_apt, remove_snap, remove_flatpak):
            with self.subTest(helper=helper_call):
                helper_call.assert_called_once()
                streamed = helper_call.call_args.kwargs.get("output_callback")
                self.assertIsNotNone(streamed)
                streamed("Removing demo…")
        self.assertEqual(lines, ["Removing demo…"] * 3)


class UserFlatpakSafetyGateTests(unittest.TestCase):
    """F-01: the user-scope Flatpak batch branch enforces is_blocked."""

    def test_blocked_user_flatpak_is_not_removed(self):
        app = _app(
            manager="Flatpak",
            package_id="org.example.Blocked",
            installation="user",
            details="",
        )
        with (
            patch("appector.actions.is_blocked", return_value=True),
            patch("appector.actions._run_command_raw") as run,
            patch("appector.actions._log_action"),
        ):
            results, _summary = actions.execute_batch_removal([app])

        run.assert_not_called()
        _app_obj, success, message = results[0]
        self.assertFalse(success)
        self.assertIn("Blocked", message)


class MixedInstallationResultTests(unittest.TestCase):
    """F-02: the same ref in two installs keeps a result per install."""

    def test_user_and_system_installs_keep_their_own_results(self):
        from appector.helper_client import HelperResult

        user_app = _app(
            manager="Flatpak",
            package_id="org.same.App",
            installation="user",
            details="",
        )
        system_app = _app(
            manager="Flatpak",
            package_id="org.same.App",
            installation="system",
            details="",
        )
        with (
            patch(
                "appector.actions.helper_client.remove_flatpak_system",
                return_value=HelperResult(ok=True, message="Removed."),
            ) as helper_call,
            patch(
                "appector.actions._run_command_raw",
                return_value=(1, "user removal failed"),
            ),
            patch("appector.actions._log_action"),
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: (
                    "/usr/bin/flatpak" if name == "flatpak" else None
                ),
            ),
        ):
            results, _summary = actions.execute_batch_removal(
                [user_app, system_app]
            )

        by_installation = {
            app.installation: (success, message)
            for app, success, message in results
        }
        self.assertFalse(by_installation["user"][0])
        # ASYNC-1: the result message is mapped from the exit code, not the
        # command's raw output.
        self.assertEqual(
            by_installation["user"][1], "Flatpak removal failed (exit code 1)."
        )
        self.assertTrue(by_installation["system"][0])
        helper_call.assert_called_once()


class FlatpakrefReviewBindingTests(unittest.TestCase):
    """S3: a changed .flatpakref after review must refuse to install."""

    def test_changed_ref_file_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = Path(temporary) / "app.flatpakref"
            ref.write_text(
                "[Flatpak Ref]\nName=Demo\nUrl=https://example.org/repo\n",
                encoding="utf-8",
            )
            reviewed = {"name": "Demo", "url": "https://example.org/repo"}
            # The file changed after review.
            ref.write_text(
                "[Flatpak Ref]\nName=Evil\nUrl=https://evil.example/repo\n",
                encoding="utf-8",
            )
            with patch("appector.actions._install_flatpak_location") as install:
                success, message = actions.install_flatpak_ref_file(
                    str(ref), reviewed_fields=reviewed
                )
        self.assertFalse(success)
        self.assertIn("changed", message)
        install.assert_not_called()

    def test_plain_http_repo_in_ref_file_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = Path(temporary) / "app.flatpakref"
            ref.write_text(
                "Name=Demo\nUrl=http://insecure.example/repo\n",
                encoding="utf-8",
            )
            with patch("appector.actions._install_flatpak_location") as install:
                success, message = actions.install_flatpak_ref_file(
                    str(ref), reviewed_fields=None
                )
        self.assertFalse(success)
        self.assertIn("HTTPS", message)
        install.assert_not_called()


class FlatpakRefStagingTests(unittest.TestCase):
    """FLATPAK-1: reviewed bytes are staged and the staged copy is installed."""

    def _write_ref(self, directory, body):
        path = Path(directory) / "app.flatpakref"
        path.write_text(body, encoding="utf-8")
        return path

    def _review(self, path):
        from appector.managers.flatpak import FlatpakRefReview

        return FlatpakRefReview([str(path)])

    def test_post_review_swap_cannot_change_the_installed_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            original = (
                "Name=Demo\n"
                "Url=https://repo.example/repo\n"
                "GPGKey=https://repo.example/key\n"
            )
            ref = self._write_ref(temporary, original)
            review = self._review(ref)
            self.addCleanup(review.close)
            reviewed = review.entries[str(ref.absolute())]
            staged_bytes = Path(reviewed["staged"]).read_bytes()

            # Replace the user-visible file after review; flatpak must still
            # receive the reviewed bytes.
            ref.write_text("Name=Evil\nUrl=https://evil.example/repo\n")

            from appector.managers import flatpak as flatpak_manager

            with patch.object(
                flatpak_manager, "_install_flatpak_location"
            ) as install:
                install.return_value = (True, "Installed.")
                success, _message = flatpak_manager.install_flatpak_ref_file(
                    str(ref),
                    True,
                    reviewed_fields=review.fields_by_path[str(ref.absolute())],
                    staged=reviewed,
                )

        self.assertTrue(success)
        target = install.call_args.args[0]
        self.assertEqual(Path(target), Path(reviewed["staged"]))
        self.assertEqual(staged_bytes, original.encode())

    def test_system_install_goes_through_the_helper_with_the_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = self._write_ref(
                temporary, "Name=Demo\nUrl=https://repo.example/repo\n"
            )
            review = self._review(ref)
            self.addCleanup(review.close)
            entry = review.entries[str(ref.absolute())]

            from appector.managers import flatpak as flatpak_manager

            with patch.object(
                flatpak_manager.helper_client, "install_flatpak_ref"
            ) as helper_install:
                helper_install.return_value = SimpleNamespace(
                    ok=True, message="Installed the reviewed Flatpak reference."
                )
                success, _message = flatpak_manager.install_flatpak_ref_file(
                    str(ref), False, staged=entry
                )

        self.assertTrue(success)
        helper_install.assert_called_once()
        helper_path, helper_digest = helper_install.call_args.args[:2]
        self.assertEqual(Path(helper_path), Path(entry["staged"]))
        self.assertEqual(helper_digest, entry["sha256"])

    def test_endpoint_allowlist_refuses_non_https_and_credentials(self):
        from appector.managers.flatpak import _flatpakref_endpoint_problem

        self.assertIsNone(
            _flatpakref_endpoint_problem({"url": "https://repo.example/repo"})
        )
        self.assertIn(
            "HTTPS",
            _flatpakref_endpoint_problem({"url": "file:///tmp/repo"}),
        )
        self.assertIn(
            "HTTPS",
            _flatpakref_endpoint_problem({"url": "ftp://repo.example/repo"}),
        )
        self.assertIn(
            "credentials",
            _flatpakref_endpoint_problem(
                {"url": "https://user:pass@repo.example/repo"}
            ),
        )
        self.assertIn(
            "host",
            _flatpakref_endpoint_problem({"runtimerepo": "https:///missing"}),
        )

    def test_review_refuses_an_unreadable_reference(self):
        from appector.managers.flatpak import FlatpakRefReview

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "empty.flatpakref"
            path.write_text("# no keys\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                FlatpakRefReview([str(path)])


class HelperFlatpakRefStagingTests(unittest.TestCase):
    """FLATPAK-1: the helper installs only a root-owned, digest-checked copy."""

    def _request(self, path, sha256):
        return {
            "version": 1,
            "action": "install-flatpak-ref",
            "nonce": "a" * 32,
            "files": [{"path": str(path), "sha256": sha256}],
        }

    def test_validation_requires_one_flatpakref(self):
        from appector.helper import RequestError, validate_request

        with tempfile.TemporaryDirectory() as temporary:
            ref = Path(temporary) / "app.flatpakref"
            ref.write_text("Name=Demo\n", encoding="utf-8")
            digest = "b" * 64
            normalized = validate_request(self._request(ref, digest))
            self.assertEqual(normalized["files"][0]["path"], str(ref))

            wrong = Path(temporary) / "app.txt"
            wrong.write_text("Name=Demo\n", encoding="utf-8")
            with self.assertRaises(RequestError):
                validate_request(self._request(wrong, digest))

    def test_helper_installs_the_staged_copy_after_verifying_the_digest(self):
        import hashlib

        from appector import helper as helper_module

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ref = root / "app.flatpakref"
            ref.write_text("Name=Demo\nUrl=https://repo.example/repo\n")
            digest = hashlib.sha256(ref.read_bytes()).hexdigest()
            staging = root / "staging"
            seen = {}

            def fake_stream(stream, command, uses_apt=False):
                seen["command"] = command
                staged = Path(command[-1])
                seen["staged"] = staged
                seen["content"] = staged.read_text(encoding="utf-8")
                return SimpleNamespace(success=True, output="", returncode=0)

            with (
                patch.object(helper_module, "HELPER_STAGING_ROOT", staging),
                patch.object(helper_module.shutil, "which",
                             return_value="/usr/bin/flatpak"),
                patch.object(helper_module, "_run_streaming", fake_stream),
                patch.dict(os.environ, {"PKEXEC_UID": "", "SUDO_UID": ""}),
            ):
                result = helper_module.handle_install_flatpak_ref(
                    {"files": [{"path": str(ref), "sha256": digest}]}, None
                )

        self.assertTrue(result["ok"], result)
        self.assertEqual(seen["command"][:5], [
            "/usr/bin/flatpak", "install", "-y", "--system", "--noninteractive",
        ])
        self.assertEqual(seen["staged"].parent.parent, staging)
        self.assertEqual(
            seen["content"], "Name=Demo\nUrl=https://repo.example/repo\n"
        )

    def test_helper_refuses_when_the_digest_does_not_match(self):
        from appector import helper as helper_module

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ref = root / "app.flatpakref"
            ref.write_text("Name=Demo\n")
            with (
                patch.object(helper_module, "HELPER_STAGING_ROOT", root / "staging"),
                patch.object(helper_module.shutil, "which",
                             return_value="/usr/bin/flatpak"),
                patch.dict(os.environ, {"PKEXEC_UID": "", "SUDO_UID": ""}),
            ):
                result = helper_module.handle_install_flatpak_ref(
                    {"files": [{"path": str(ref), "sha256": "c" * 64}]}, None
                )

        self.assertFalse(result["ok"])
        self.assertIn("changed before installation", result["message"])


class FlatpakInstallCommandTests(unittest.TestCase):
    """S3: explicit flathub remote and option terminator."""

    def test_app_id_install_uses_explicit_remote_and_terminator(self):
        with patch("appector.actions.shutil.which", return_value="/usr/bin/flatpak"):
            cmd, error = actions._flatpak_install_command(
                "org.example.GraphicsEditor", True, remote="flathub"
            )
        self.assertIsNone(error)
        self.assertIn("flathub", cmd)
        self.assertIn("--", cmd)
        self.assertEqual(cmd[-1], "org.example.GraphicsEditor")

    def test_relative_file_target_becomes_absolute(self):
        """S3: local file targets reach flatpak as absolute paths."""
        from appector import managers

        with (
            patch(
                "appector.managers.flatpak.shutil.which",
                return_value="/usr/bin/flatpak",
            ),
            patch("appector.managers.flatpak._run_command_stream") as run,
            patch("appector.managers.flatpak._log_action"),
        ):
            run.return_value = (True, "ok")
            success, _message = managers.flatpak._install_flatpak_location(
                "app.flatpakref", True
            )
        self.assertTrue(success)
        cmd = run.call_args.args[0]
        self.assertTrue(Path(cmd[-1]).is_absolute(), cmd)
        self.assertIn("--", cmd)


class StandaloneAppImageRemovalTests(unittest.TestCase):
    """S8: standalone AppImage deletion is validated like any other removal."""

    def test_removal_outside_allowed_roots_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            victim = Path(temporary) / "evil.AppImage"
            victim.write_bytes(b"\x7fELF fake")
            app = _app(
                manager="AppImage",
                package_id=str(victim),
                removal_paths=[],
            )
            with patch("appector.actions._log_action"):
                success, message = actions.execute_removal(app)
            self.assertFalse(success)
            self.assertIn("Refusing", message)
            self.assertTrue(victim.exists())

    def test_removal_inside_home_applications_is_allowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            applications = home / "Applications"
            applications.mkdir()
            appimage = applications / "demo.AppImage"
            appimage.write_bytes(b"\x7fELF fake")
            app = _app(
                manager="AppImage",
                package_id=str(appimage),
                removal_paths=[],
            )
            with (
                patch.object(Path, "home", return_value=home),
                patch("appector.actions._log_action"),
            ):
                success, _message = actions.execute_removal(app)
        self.assertTrue(success)
        self.assertFalse(appimage.exists())


class SnapCriticalCascadeTests(unittest.TestCase):
    """S11: the appector cascade check protects its own dependencies."""

    def test_plan_containing_appector_is_blocked(self):
        self.assertTrue(policy.is_critical_apt_package_name("appector"))
        self.assertTrue(
            policy.is_blocked(_app(manager="APT", package_id="appector"))
        )


class SimulationInstallSetParserTests(unittest.TestCase):
    """P1-C: the install/upgrade set the root side compares against."""

    REALISTIC = (
        "NOTE: This is only a simulation!\n"
        "Reading package lists...\n"
        "The following packages will be REMOVED:\n"
        "  old-thing\n"
        "The following NEW packages will be installed:\n"
        "  newpkg libdep\n"
        "The following packages will be upgraded:\n"
        "  upgdep\n"
        "1 upgraded, 2 newly installed, 1 to remove and 0 not upgraded.\n"
        "Inst newpkg (1.0 Ubuntu:26.10/now [amd64])\n"
        "Conf newpkg (1.0 Ubuntu:26.10/now [amd64])\n"
        "Inst libdep (2.0 Ubuntu:26.10/now [amd64])\n"
        "Inst upgdep (3.0 Ubuntu:26.10/now [amd64])\n"
        "Remv old-thing [0.9]\n"
    )

    def test_parses_trace_lines_and_sections(self):
        parsed = policy._parse_apt_simulation_install_set(self.REALISTIC)
        self.assertEqual(
            sorted(parsed), ["libdep", "newpkg", "upgdep"]
        )

    def test_removals_are_not_part_of_the_install_set(self):
        parsed = policy._parse_apt_simulation_install_set(self.REALISTIC)
        self.assertNotIn("old-thing", parsed)

    def test_section_only_output_still_parses(self):
        section_only = (
            "The following NEW packages will be installed:\n"
            "  alpha beta\n"
            "2 newly installed, 0 to remove.\n"
        )
        self.assertEqual(
            sorted(
                policy._parse_apt_simulation_install_set(section_only)
            ),
            ["alpha", "beta"],
        )

    def test_architecture_qualifiers_are_kept_verbatim(self):
        output = "Inst libfoo:i386 (1.0) [i386]\n"
        self.assertEqual(
            policy._parse_apt_simulation_install_set(output),
            ["libfoo:i386"],
        )

    def test_no_transaction_means_empty_set(self):
        self.assertEqual(
            policy._parse_apt_simulation_install_set(
                "0 upgraded, 0 newly installed, 0 to remove.\n"
            ),
            [],
        )

    def test_install_plan_effects_change_the_plan_hash(self):
        """The effects list is bound by the hash, not merely carried."""
        without = Plan(action="install-deb", package_ids=["demo-pkg"])
        with_effects = Plan(
            action="install-deb",
            package_ids=["demo-pkg"],
            effects=["demo-pkg", "libdep"],
        )
        self.assertNotEqual(without.plan_hash, with_effects.plan_hash)
        # Order must not matter.
        reordered = Plan(
            action="install-deb",
            package_ids=["demo-pkg"],
            effects=["libdep", "demo-pkg"],
        )
        self.assertEqual(with_effects.plan_hash, reordered.plan_hash)


if __name__ == "__main__":
    unittest.main()
