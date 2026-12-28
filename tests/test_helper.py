"""Helper protocol and validation tests (ADR-0003, S6 acceptance).

The helper's validation runs unprivileged here: hostile requests must be
rejected before any subprocess executes. Execution paths are exercised with
fakes; the real privileged run happens in the VM integration job.
"""

import hashlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import helper, helper_client
from appector.helper import RequestError, validate_request
from appector.plans import Plan


def _nonce():
    return "a" * 32


def _plan(action="remove", package_ids=("demo-pkg",), removed=("demo-pkg",)):
    return Plan(
        action=action,
        package_ids=list(package_ids),
        removed_preview=list(removed),
    )


def _request(**overrides):
    plan = _plan()
    request = {
        "version": 1,
        "action": "remove-apt",
        "nonce": _nonce(),
        "packages": ["demo-pkg"],
        "purge": False,
        "plan": {
            "action": plan.action,
            "package_ids": plan.package_ids,
            "removed_preview": plan.removed_preview,
            "text": "",
            "plan_hash": plan.plan_hash,
        },
        "plan_hash": plan.plan_hash,
    }
    request.update(overrides)
    return request


def _request_with_plan(plan, **overrides):
    """A remove-apt request bound to an explicit plan (P1-A tests)."""
    request = _request()
    request["plan"] = {
        "action": plan.action,
        "package_ids": plan.package_ids,
        "removed_preview": plan.removed_preview,
        "text": "",
        "plan_hash": plan.plan_hash,
    }
    request["plan_hash"] = plan.plan_hash
    request.update(overrides)
    return request


def _install_deb_request(files, package_ids=("demo-pkg",), effects=(),
                         removed=()):
    """A complete install-deb request: reviewed files + confirmed plan.

    P1-C: install-deb requires a plan naming the reviewed packages and the
    reviewed simulation's install/upgrade and removal sets.
    """
    plan = Plan(
        action="install-deb",
        package_ids=list(package_ids),
        removed_preview=list(removed),
        effects=list(effects),
    )
    return {
        "version": 1,
        "action": "install-deb",
        "nonce": _nonce(),
        "files": files,
        "plan": helper_client._plan_payload(plan),
        "plan_hash": plan.plan_hash,
    }


def _fake_root_apt(package_name="demo-pkg",
                   simulation="0 upgraded, 0 newly installed, "
                              "0 to remove and 0 not upgraded.\n",
                   returncode=0):
    """Stand-in for the root side's dpkg-deb field read + apt simulation."""
    def fake(command, **_kwargs):
        if "--field" in command:
            return 0, f"{package_name}\n"
        return returncode, simulation
    return fake


class ValidationTests(unittest.TestCase):
    def test_valid_remove_apt_request_passes(self):
        normalized = validate_request(_request())
        self.assertEqual(normalized["action"], "remove-apt")
        self.assertEqual(normalized["packages"], ["demo-pkg"])

    def test_unknown_top_level_keys_are_rejected(self):
        with self.assertRaises(RequestError):
            validate_request(_request(surprise="--exec-me"))

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(RequestError):
            validate_request(_request(action="run-anything"))

    def test_wrong_protocol_version_is_rejected(self):
        with self.assertRaises(RequestError):
            validate_request(_request(version=2))

    def test_bad_nonce_is_rejected(self):
        for nonce in (None, "", "xyz", "a" * 31, "a" * 33, "A" * 32, 5):
            with self.subTest(nonce=nonce):
                with self.assertRaises(RequestError):
                    validate_request(_request(nonce=nonce))

    def test_option_like_package_names_are_rejected(self):
        for packages in (["-rf"], ["--reinstall"], ["a;b"], ["a b"], ["$(x)"],
                         ["a\nb"], [""], [".."]):
            with self.subTest(packages=packages):
                with self.assertRaises(RequestError):
                    validate_request(_request(packages=packages))

    def test_oversized_package_list_is_rejected(self):
        with self.assertRaises(RequestError):
            validate_request(_request(packages=[f"pkg{i}" for i in range(200)]))

    def test_an_over_cap_plan_lifts_the_request_ceiling(self):
        """The one-shot consent raises the request cap to the plan cap.

        The client's own payload builder serialises the plan, so the flag
        and the hash it is bound to travel exactly as the real flow sends
        them.
        """
        packages = [f"pkg{index}" for index in range(150)]
        plan = Plan(action="remove", package_ids=packages,
                    removed_preview=packages)
        plan.allow_over_cap()

        request = _request(packages=packages)
        request["plan"] = helper_client._plan_payload(plan)
        request["plan_hash"] = plan.plan_hash

        normalized = validate_request(request)
        self.assertTrue(normalized["plan"].cap_override)

    def test_the_same_list_without_the_consent_is_still_rejected(self):
        packages = [f"pkg{index}" for index in range(150)]
        plan = Plan(action="remove", package_ids=packages,
                    removed_preview=packages)

        request = _request(packages=packages)
        request["plan"] = helper_client._plan_payload(plan)
        request["plan_hash"] = plan.plan_hash

        with self.assertRaises(RequestError):
            validate_request(request)

    def test_cap_override_must_be_a_boolean(self):
        # Coercion is not validation: "yes" is truthy but not a JSON
        # boolean, so it may not relax the cap.
        request = _request()
        request["plan"]["cap_override"] = "yes"
        with self.assertRaises(RequestError) as caught:
            validate_request(request)
        self.assertIn("cap_override", str(caught.exception))

    def test_a_cap_override_with_a_stale_hash_is_rejected(self):
        # The flag is part of the hashed payload: flipping it without
        # re-hashing fails the very hash check the consent relies on.
        request = _request()
        request["plan"]["cap_override"] = True
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_missing_plan_is_rejected_for_apt_actions(self):
        request = _request()
        del request["plan"]
        del request["plan_hash"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_plan_hash_mismatch_is_rejected(self):
        request = _request(plan_hash="b" * 64)
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_tampered_plan_body_is_rejected(self):
        request = _request()
        request["plan"]["removed_preview"] = ["demo-pkg", "innocent-bystander"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_client_autoremove_plan_passes_helper_validation(self):
        """Regression (0.4.2): the client's real autoremove plan must validate.

        `get_apt_autoremove_preview()` builds ``Plan(action="autoremove")``
        while `validate_request()` demanded "apt-autoremove", so every
        autoremove through the helper was refused with "Plan action does not
        match autoremove." before anything ran. This test builds the plan with
        the client's own preview function and serialises it with the client's
        own payload builder, then sends it through the real validator.
        """
        from appector import actions

        simulation = (
            "Reading package lists...\n"
            "The following packages will be REMOVED:\n"
            "  leaf-a leaf-b\n"
            "Remv leaf-a [1.0-1]\n"
            "Remv leaf-b [2.0-1]\n"
            "0 upgraded, 0 newly installed, 2 to remove\n"
        )
        with patch.object(
            actions, "_run_command_raw", return_value=(0, simulation)
        ):
            success, packages, _space, _raw, plan = (
                actions.get_apt_autoremove_preview()
            )
        self.assertTrue(success)
        self.assertEqual(packages, ["leaf-a", "leaf-b"])
        self.assertEqual(plan.action, "autoremove")

        # Exactly what helper_client.run_helper() puts on the wire.
        request = {
            "version": 1,
            "action": "apt-autoremove",
            "nonce": _nonce(),
            "plan": helper_client._plan_payload(plan),
            "plan_hash": plan.plan_hash,
        }
        normalized = validate_request(request)
        self.assertEqual(normalized["action"], "apt-autoremove")
        self.assertEqual(normalized["plan"].action, "autoremove")
        self.assertEqual(
            normalized["plan"].removed_preview, ["leaf-a", "leaf-b"]
        )

    def test_autoremove_plan_accepts_only_the_transaction_kind_name(self):
        """One name everywhere: the helper action id is not a plan action."""
        plan = _plan(action="autoremove", package_ids=(), removed=("leaf-a",))
        request = {
            "version": 1,
            "action": "apt-autoremove",
            "nonce": _nonce(),
            "plan": helper_client._plan_payload(plan),
            "plan_hash": plan.plan_hash,
        }
        validate_request(request)

        mismatched = Plan(
            action="apt-autoremove", package_ids=[], removed_preview=["leaf-a"]
        )
        request["plan"] = helper_client._plan_payload(mismatched)
        request["plan_hash"] = mismatched.plan_hash
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_purge_flag_accepts_only_json_booleans(self):
        """P1-A: coercion is not validation — "false" must not become True."""
        purge_request = _request_with_plan(_plan(action="purge"), purge=True)
        self.assertIs(validate_request(purge_request)["purge"], True)
        self.assertIs(validate_request(_request(purge=False))["purge"], False)
        # A missing flag defaults to False (a plain remove).
        request = _request()
        del request["purge"]
        self.assertIs(validate_request(request)["purge"], False)
        for bad in ("false", "true", 0, 1, None, [], {}, 1.0):
            with self.subTest(purge=bad):
                with self.assertRaises(RequestError):
                    validate_request(_request(purge=bad))

    def test_purge_flag_must_match_the_confirmed_plan(self):
        """P1-A: a purge flag may only execute a purge plan and vice versa."""
        # purge=False with the default "remove" plan: fine.
        validate_request(_request(purge=False))

        # purge=True with the default "remove" plan: refused.
        with self.assertRaises(RequestError):
            validate_request(_request(purge=True))

        # purge=False with an explicit "purge" plan: refused.
        with self.assertRaises(RequestError):
            validate_request(
                _request_with_plan(_plan(action="purge"), purge=False)
            )

        # purge=True with an explicit "purge" plan: fine.
        validate_request(
            _request_with_plan(_plan(action="purge"), purge=True)
        )

    def test_batch_plan_actions_are_explicit(self):
        """P1-A: batch plans name the operation, not a permissive family."""
        batch_remove = _request_with_plan(_plan(action="batch-remove"))
        batch_purge = _request_with_plan(
            _plan(action="batch-remove"), purge=True
        )
        # A batch-remove plan executed as a purge is the dangerous
        # direction: refused.
        with self.assertRaises(RequestError):
            validate_request(batch_purge)

        # The matching combinations validate.
        validate_request(batch_remove)
        validate_request(
            _request_with_plan(_plan(action="batch-purge"), purge=True)
        )
        with self.assertRaises(RequestError):
            validate_request(
                _request_with_plan(_plan(action="batch-purge"))
            )

    def test_residual_purge_requires_a_purge_plan(self):
        request = _request(action="purge-residual")
        request["packages"] = ["demo-pkg"]
        request.pop("purge", None)
        request["options"] = {"skip_unreadable_backup": True}
        request["plan"] = {
            "action": "purge",
            "package_ids": ["demo-pkg"],
            "removed_preview": ["demo-pkg"],
            "text": "",
            "plan_hash": _plan(action="purge").plan_hash,
        }
        request["plan_hash"] = _plan(action="purge").plan_hash
        normalized = validate_request(request)
        self.assertTrue(normalized["skip_unreadable_backup"])

        # A remove plan must never authorise the residual purge.
        request["plan"] = {
            "action": "remove",
            "package_ids": ["demo-pkg"],
            "removed_preview": ["demo-pkg"],
            "text": "",
            "plan_hash": _plan(action="remove").plan_hash,
        }
        request["plan_hash"] = _plan(action="remove").plan_hash
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_options_are_a_strict_surface(self):
        """P1-A: unknown options and non-boolean values are rejected."""
        def residual_with_options(options):
            request = _request(action="purge-residual")
            request["packages"] = ["demo-pkg"]
            request.pop("purge", None)
            request["options"] = options
            plan = _plan(action="purge")
            request["plan"] = {
                "action": plan.action,
                "package_ids": plan.package_ids,
                "removed_preview": plan.removed_preview,
                "text": "",
                "plan_hash": plan.plan_hash,
            }
            request["plan_hash"] = plan.plan_hash
            return request

        for bad_options in (
            {"skip_unreadable_backup": "false"},
            {"skip_unreadable_backup": 1},
            {"skip_unreadable_backup": None},
            {"skip_unreadable_backup": []},
            {"unknown_option": True},
            "not-a-dict",
            42,
        ):
            with self.subTest(options=bad_options):
                with self.assertRaises(RequestError):
                    validate_request(residual_with_options(bad_options))

        # A well-formed options payload validates.
        normalized = validate_request(
            residual_with_options({"skip_unreadable_backup": False})
        )
        self.assertFalse(normalized["skip_unreadable_backup"])

        # options are not accepted for actions that do not use them.
        request = _request()
        request["options"] = {"skip_unreadable_backup": True}
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_snap_names_use_their_own_grammar(self):
        request = _request(action="remove-snap")
        request["packages"] = ["browser"]
        del request["plan"]
        del request["plan_hash"]
        normalized = validate_request(request)
        self.assertEqual(normalized["packages"], ["browser"])
        request["packages"] = ["--dangerous"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_flatpak_refs_use_their_own_grammar(self):
        request = _request(action="remove-flatpak-system")
        request["packages"] = ["org.example.GraphicsEditor"]
        del request["plan"]
        del request["plan_hash"]
        normalized = validate_request(request)
        self.assertEqual(normalized["packages"], ["org.example.GraphicsEditor"])
        request["packages"] = ["-x"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_install_deb_file_entries_are_strict(self):
        good = [{"path": "/home/u/x.deb", "sha256": "c" * 64}]
        self.assertEqual(
            validate_request(_install_deb_request(good))["files"], good
        )
        for bad in (
            [{"path": "relative.deb", "sha256": "c" * 64}],
            [{"path": "/tmp/x.txt", "sha256": "c" * 64}],
            [{"path": "/tmp/x.deb", "sha256": "short"}],
            [{"path": "/tmp/x.deb", "sha256": "c" * 64, "extra": 1}],
            [{"path": "/tmp/x.deb"}],
            [],
            "not-a-list",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(RequestError):
                    validate_request(_install_deb_request(bad))

    def test_install_deb_requires_a_matching_install_plan(self):
        """P1-C: no plan, or a plan for another operation, is refused."""
        files = [{"path": "/home/u/x.deb", "sha256": "c" * 64}]

        no_plan = _install_deb_request(files)
        del no_plan["plan"]
        del no_plan["plan_hash"]
        with self.assertRaises(RequestError):
            validate_request(no_plan)

        wrong_action = _install_deb_request(files)
        other = _plan(action="remove")
        wrong_action["plan"] = helper_client._plan_payload(other)
        wrong_action["plan_hash"] = other.plan_hash
        with self.assertRaises(RequestError):
            validate_request(wrong_action)

        empty_ids = _install_deb_request(files, package_ids=())
        with self.assertRaises(RequestError):
            validate_request(empty_ids)

        # The well-formed plan validates and carries its effects.
        normalized = validate_request(
            _install_deb_request(files, effects=("demo-pkg", "libdep"))
        )
        self.assertEqual(normalized["plan"].action, "install-deb")
        self.assertEqual(normalized["plan"].effects, ["demo-pkg", "libdep"])

    def test_install_plan_effects_are_hash_bound(self):
        """P1-C: tampering with the effects list breaks the plan hash."""
        request = _install_deb_request(
            [{"path": "/home/u/x.deb", "sha256": "c" * 64}],
            effects=("demo-pkg",),
        )
        request["plan"]["effects"] = ["demo-pkg", "surprise-dependency"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_newlines_anywhere_are_rejected(self):
        with self.assertRaises(RequestError):
            validate_request(_request(packages=["ok\n--evil"]))

    def test_apt_upgrade_plan_must_not_preview_removals(self):
        plan = _plan(action="apt-upgrade", package_ids=["demo-pkg"], removed=[])
        request = _request(action="apt-upgrade", packages=["demo-pkg"])
        request["plan"].update(
            action="apt-upgrade", removed_preview=[], plan_hash=plan.plan_hash
        )
        request["plan_hash"] = plan.plan_hash
        validate_request(request)  # ok

        sneaky = _plan(action="apt-upgrade", package_ids=["demo-pkg"],
                       removed=["sudo"])
        request["plan"].update(
            action="apt-upgrade", removed_preview=["sudo"], plan_hash=sneaky.plan_hash
        )
        request["plan_hash"] = sneaky.plan_hash
        with self.assertRaises(RequestError):
            validate_request(request)


class ProcessRequestTests(unittest.TestCase):
    def _run(self, request, authorized_action=None):
        stream = io.StringIO()
        result = helper.process_request(
            request, stream=stream, authorized_action=authorized_action
        )
        return result, [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_rejected_request_emits_no_start_event(self):
        request = _request(action="nonexistent-action")
        result, events = self._run(request)
        self.assertFalse(result["ok"])
        self.assertTrue(result["message"].startswith("Rejected"))
        self.assertEqual([event["type"] for event in events], ["result"])

    def test_action_mismatch_with_authorization_is_rejected(self):
        request = _request(action="remove-apt")
        result, events = self._run(request, authorized_action="install-deb")
        self.assertFalse(result["ok"])
        self.assertIn("does not match", result["message"])
        self.assertEqual(events[0]["type"], "result")

    def test_missing_tool_reports_failure(self):
        request = _request()
        with patch("appector.helper.shutil.which", return_value=None):
            result, events = self._run(request)
        self.assertFalse(result["ok"])
        self.assertIn("apt-get", result["message"])
        types = [event["type"] for event in events]
        self.assertEqual(types, ["start", "result"])

    def test_remove_apt_gates_fail_before_execution(self):
        request = _request()
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt") as simulate,
            patch("appector.helper._run_streaming") as run,
        ):
            simulate.return_value = (0, "Remv demo-pkg\nRemv surprise-pkg",
                                     ["demo-pkg", "surprise-pkg"])
            result, events = self._run(request)
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("surprise-pkg", result["message"])

    def test_contradictory_purge_request_never_runs_apt(self):
        """P1-A handler-level: a purge flag on a remove plan executes nothing."""
        for purge_value, plan_action in (
            (True, "remove"),        # purge requested, remove confirmed
            (False, "purge"),        # remove requested, purge confirmed
            ("false", "remove"),     # truthy string must not become a purge
            (True, "batch-remove"),  # batch confirmed for the other operation
        ):
            with self.subTest(purge=purge_value, plan=plan_action):
                request = _request_with_plan(
                    _plan(action=plan_action), purge=purge_value
                )
                with (
                    patch("appector.helper.shutil.which",
                          return_value="/usr/bin/apt-get"),
                    patch("appector.helper._simulate_apt"),
                    patch("appector.helper._run_streaming") as run,
                    patch("appector.residual._backup_user_conffiles") as backup,
                ):
                    result, events = self._run(request)
                self.assertFalse(result["ok"])
                run.assert_not_called()
                backup.assert_not_called()
                self.assertEqual([e["type"] for e in events], ["result"])
                self.assertNotIn("start", [e["type"] for e in events])


class AutoremoveNonInteractiveTests(unittest.TestCase):
    """S-05: autoremove inherits the non-interactive dpkg options."""

    def test_autoremove_runs_through_apt_command(self):
        request = {"packages": [], "plan": _plan(action="autoremove")}
        stream = io.StringIO()
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt") as simulate,
            patch("appector.helper._critical_apt_gate", return_value=(True, "")),
            patch("appector.helper._run_streaming") as run,
        ):
            simulate.return_value = (0, "Remv demo-pkg", ["demo-pkg"])
            run.return_value = SimpleNamespace(
                success=True, output="", returncode=0
            )
            result = helper.handle_apt_autoremove(request, stream)

        command = run.call_args.args[1]
        joined = " ".join(command)
        self.assertIn("autoremove", command)
        self.assertIn("--force-confold", joined)
        self.assertIn("--force-confdef", joined)
        self.assertIn("-y", command)
        self.assertTrue(result["ok"])


class RemovePurgeBackupTests(unittest.TestCase):
    """S-01: a purge makes the promised conffile backup first."""

    def _run(self, purge, backup_result=None, backup_error=None, user=None):
        stream = io.StringIO()
        events = []
        stream.emit = lambda kind, **fields: events.append((kind, fields))
        commands = []

        def fake_stream(_stream, command, uses_apt=True):
            commands.append(command)
            return SimpleNamespace(success=True, output="", returncode=0)

        # P1-A: the plan must name the operation the purge flag requests —
        # the handler refuses a contradictory pair before touching apt.
        plan = _plan(action="purge" if purge else "remove")
        request = {
            "packages": ["demo-pkg"],
            "plan": plan,
            "purge": purge,
        }
        backup_kwargs = (
            {"return_value": backup_result}
            if backup_error is None
            else {"side_effect": backup_error}
        )
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch(
                "appector.helper._simulate_apt",
                return_value=(0, "Remv demo-pkg", ["demo-pkg"]),
            ),
            patch("appector.helper._critical_apt_gate", return_value=(True, "")),
            patch(
                "appector.residual._backup_user_conffiles", **backup_kwargs
            ) as backup,
            patch("appector.residual.prune_old_purge_backups"),
            patch("appector.helper._run_streaming", side_effect=fake_stream),
            patch("appector.helper._target_user", return_value=user),
            patch("appector.residual._chown_tree"),
            patch.dict(os.environ),
        ):
            result = helper.handle_remove_apt(request, stream)
        return result, commands, events, backup

    def test_purge_backs_up_before_execution(self):
        result, commands, _events, backup = self._run(
            True, backup_result=(Path("/tmp/backup"), 3)
        )
        backup.assert_called_once_with(["demo-pkg"])
        self.assertTrue(result["ok"])
        self.assertEqual(len(commands), 1)
        self.assertIn("purge", commands[0])

    def test_remove_does_not_back_up(self):
        _result, commands, _events, backup = self._run(False)
        backup.assert_not_called()
        self.assertEqual(len(commands), 1)

    def test_failed_backup_refuses_the_purge(self):
        result, commands, _events, _backup = self._run(
            True, backup_error=OSError("disk full")
        )
        self.assertFalse(result["ok"])
        self.assertIn("Backup failed", result["message"])
        self.assertEqual(commands, [])

    def test_backup_event_is_emitted_for_the_invoking_user(self):
        user = SimpleNamespace(
            pw_dir="/tmp", pw_uid=os.getuid(), pw_gid=os.getgid()
        )
        _result, _commands, events, _backup = self._run(
            True, backup_result=(Path("/tmp/backup"), 2), user=user
        )
        self.assertEqual(events[0][0], "backup")
        self.assertEqual(events[0][1]["files"], 2)


class PerPackageIsolationTests(unittest.TestCase):
    """One refused package must not cancel the rest of its group."""

    @staticmethod
    def _stream():
        stream = io.StringIO()
        events = []
        stream.emit = lambda kind, **fields: events.append((kind, fields))
        return stream, events

    @staticmethod
    def _apt_patches():
        return (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "Remv p1 p2 p3", ["p1", "p2", "p3"])),
            patch("appector.helper._critical_apt_gate", return_value=(True, "")),
        )

    def test_failed_apt_batch_retries_each_package_and_reports_each(self):
        stream, events = self._stream()
        outcomes = [
            # The whole-batch run apt refused…
            SimpleNamespace(success=False, output="Reading lists...",
                            returncode=100),
            # …then one retry per package: p1 and p3 go, p2 stays.
            SimpleNamespace(success=True, output="", returncode=0),
            SimpleNamespace(success=False, output="E: p2 is held",
                            returncode=100),
            SimpleNamespace(success=True, output="", returncode=0),
        ]
        commands = []

        def fake_stream(_stream, command, uses_apt=True):
            commands.append(command)
            return outcomes[len(commands) - 1]

        which, simulate, gate = self._apt_patches()
        with (
            which,
            simulate,
            gate,
            patch("appector.helper._run_streaming",
                  side_effect=fake_stream),
        ):
            result = helper.handle_remove_apt(
                {"packages": ["p1", "p2", "p3"], "plan": None,
                 "purge": False},
                stream,
            )

        self.assertFalse(result["ok"])
        # One batch run plus one retry per package — not one run total.
        self.assertEqual(len(commands), 4)
        self.assertEqual(
            [command[-1] for command in commands[1:]], ["p1", "p2", "p3"]
        )
        self.assertIn("1 of 3 package(s) could not be removed", result["message"])
        self.assertIn("p2", result["message"])
        self.assertNotIn("Reading lists", result["message"])

        package_events = [
            fields for kind, fields in events if kind == "package"
        ]
        self.assertEqual(
            [(fields["package"], fields["ok"]) for fields in package_events],
            [("p1", True), ("p2", False), ("p3", True)],
        )
        # The failed package carries its own mapped reason, never raw apt.
        self.assertIn("E: p2 is held", package_events[1]["message"])
        self.assertNotIn("Reading lists", package_events[1]["message"])

    def test_successful_apt_batch_stays_one_run_without_events(self):
        stream, events = self._stream()
        runs = []

        def fake_stream(_stream, command, uses_apt=True):
            runs.append(command)
            return SimpleNamespace(success=True, output="", returncode=0)

        which, simulate, gate = self._apt_patches()
        with (
            which,
            simulate,
            gate,
            patch("appector.helper._run_streaming",
                  side_effect=fake_stream),
        ):
            result = helper.handle_remove_apt(
                {"packages": ["p1", "p2", "p3"], "plan": None,
                 "purge": False},
                stream,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Removed.")
        self.assertEqual(len(runs), 1)
        self.assertEqual(
            [fields for kind, fields in events if kind == "package"], []
        )

    def test_cancelled_apt_batch_does_not_retry(self):
        stream, events = self._stream()
        runs = []

        def fake_stream(_stream, command, uses_apt=True):
            runs.append(command)
            stream.cancelled = True
            return SimpleNamespace(success=False, output="", returncode=130,
                                   cancelled=True)

        which, simulate, gate = self._apt_patches()
        with (
            which,
            simulate,
            gate,
            patch("appector.helper._run_streaming",
                  side_effect=fake_stream),
        ):
            result = helper.handle_remove_apt(
                {"packages": ["p1", "p2"], "plan": None, "purge": False},
                stream,
            )

        self.assertFalse(result["ok"])
        self.assertEqual(len(runs), 1)
        self.assertEqual(
            [fields for kind, fields in events if kind == "package"], []
        )
        self.assertIn("cancelled", result["message"].lower())

    def test_snap_reports_each_package_separately(self):
        stream, events = self._stream()
        outcomes = [
            SimpleNamespace(success=True, output="", returncode=0),
            SimpleNamespace(success=False, output="snap refused b",
                            returncode=1),
        ]
        runs = []

        def fake_stream(_stream, command, uses_apt=False):
            runs.append(command)
            return outcomes[len(runs) - 1]

        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming",
                  side_effect=fake_stream),
        ):
            result = helper.handle_remove_snap(
                {"packages": ["a", "b"]}, stream
            )

        self.assertFalse(result["ok"])
        self.assertEqual(len(runs), 2)
        self.assertIn("FAILED b", result["message"])
        package_events = [
            fields for kind, fields in events if kind == "package"
        ]
        self.assertEqual(
            [(fields["package"], fields["ok"]) for fields in package_events],
            [("a", True), ("b", False)],
        )
        self.assertIn("Snap removal failed", package_events[1]["message"])

    def test_flatpak_removes_one_ref_at_a_time_with_events(self):
        stream, events = self._stream()
        outcomes = [
            SimpleNamespace(success=True, output="", returncode=0),
            SimpleNamespace(success=False, output="No installed ref matches b",
                            returncode=1),
        ]
        runs = []

        def fake_stream(_stream, command, uses_apt=False):
            runs.append(command)
            return outcomes[len(runs) - 1]

        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/flatpak"),
            patch("appector.helper._run_streaming",
                  side_effect=fake_stream),
        ):
            result = helper.handle_remove_flatpak_system(
                {"packages": ["org.a", "org.b"], "installation": "system"},
                stream,
            )

        self.assertFalse(result["ok"])
        # One ref per run: a single unknown ref can no longer cancel the
        # whole group before anything is uninstalled.
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0][-1], "org.a")
        self.assertEqual(runs[1][-1], "org.b")
        self.assertIn("FAILED org.b", result["message"])
        package_events = [
            fields for kind, fields in events if kind == "package"
        ]
        self.assertEqual(
            [(fields["package"], fields["ok"]) for fields in package_events],
            [("org.a", True), ("org.b", False)],
        )


class InstallDebSwapTests(unittest.TestCase):
    """S1 acceptance: a swapped staged file results in refusal."""

    def test_swapped_staged_file_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "demo.deb"
            original.write_bytes(b"reviewed-bytes")
            reviewed_hash = hashlib.sha256(b"reviewed-bytes").hexdigest()

            # Between review and install, the file is replaced.
            original.write_bytes(b"evil-maintainer-scripts")

            with (
                patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch.dict(os.environ, {"PKEXEC_UID": "", "SUDO_UID": ""}),
            ):
                stream = io.StringIO()
                result = helper.process_request(
                    _install_deb_request(
                        [{"path": str(original), "sha256": reviewed_hash}]
                    ),
                    stream=stream,
                )
            self.assertFalse(result["ok"])
            self.assertIn("changed before installation", result["message"])

    def test_matching_file_installs_root_copy_not_user_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "demo.deb"
            source.write_bytes(b"reviewed-bytes")
            reviewed_hash = hashlib.sha256(b"reviewed-bytes").hexdigest()

            with (
                patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch("appector.helper._run_command_raw",
                      side_effect=_fake_root_apt()),
                patch("appector.helper._run_streaming") as run,
                patch.dict(os.environ, {"PKEXEC_UID": "", "SUDO_UID": ""}),
            ):
                run_result = type("R", (), {
                    "success": True, "output": "installed", "returncode": 0,
                })()
                run.return_value = run_result
                stream = io.StringIO()
                result = helper.process_request(
                    _install_deb_request(
                        [{"path": str(source), "sha256": reviewed_hash}]
                    ),
                    stream=stream,
                )
            self.assertTrue(result["ok"])
            installed_paths = run.call_args.args[1]
            # The install must run on the root-owned copy, never the
            # user-writable source path (S1).
            self.assertNotIn(str(source), installed_paths)
            self.assertTrue(
                str(installed_paths[-1]).startswith(
                    str(Path(temporary) / "staging")
                )
            )


class InstallDebPlanBindingTests(unittest.TestCase):
    """P1-C: the helper re-simulates against the root-owned copies.

    Consent is bound to the reviewed transaction: identity drift,
    unexpected removals and install-set drift all refuse *before* any
    privileged install command runs.
    """

    def _run(self, plan_kwargs, simulation, package_name="demo-pkg",
             returncode=0):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "demo.deb"
            source.write_bytes(b"reviewed-bytes")
            digest = hashlib.sha256(b"reviewed-bytes").hexdigest()
            request = _install_deb_request(
                [{"path": str(source), "sha256": digest}], **plan_kwargs
            )
            with (
                patch("appector.helper.shutil.which",
                      return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch(
                    "appector.helper._run_command_raw",
                    side_effect=_fake_root_apt(
                        package_name=package_name,
                        simulation=simulation,
                        returncode=returncode,
                    ),
                ),
                patch("appector.helper._run_streaming") as run,
                patch.dict(os.environ, {"PKEXEC_UID": "", "SUDO_UID": ""}),
            ):
                result = helper.process_request(
                    request, stream=io.StringIO()
                )
            return result, run

    def test_staged_identity_must_match_the_plan(self):
        result, run = self._run(
            {"package_ids": ("demo-pkg",)},
            simulation="0 upgraded, 0 newly installed, 0 to remove.\n",
            package_name="other-pkg",
        )
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("do not match the confirmed plan", result["message"])
        self.assertIn("other-pkg", result["message"])

    def test_unreviewed_removals_refuse_the_install(self):
        simulation = (
            "The following packages will be REMOVED:\n"
            "  innocent-bystander\n"
            "Remv innocent-bystander [1.0-1]\n"
            "0 upgraded, 0 newly installed, 1 to remove.\n"
        )
        result, run = self._run(
            {"package_ids": ("demo-pkg",)}, simulation=simulation
        )
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("would now also remove", result["message"])
        self.assertIn("innocent-bystander", result["message"])

    def test_install_set_drift_refuses_the_install(self):
        simulation = (
            "The following NEW packages will be installed:\n"
            "  demo-pkg surprise-dependency\n"
            "Inst demo-pkg (1.0)\n"
            "Inst surprise-dependency (2.0)\n"
        )
        # The review saw only demo-pkg; the root side now sees an extra
        # dependency the user never confirmed.
        result, run = self._run(
            {"package_ids": ("demo-pkg",), "effects": ("demo-pkg",)},
            simulation=simulation,
        )
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("changed since it was reviewed", result["message"])
        self.assertIn("surprise-dependency", result["message"])

    def test_failed_root_simulation_refuses_the_install(self):
        result, run = self._run(
            {"package_ids": ("demo-pkg",)},
            simulation="E: Unable to locate package demo-pkg\n",
            returncode=100,
        )
        run.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertIn("APT simulation", result["message"])


class AptUpdateHelperTests(unittest.TestCase):
    """F-03: the update check refreshes the APT lists through the helper."""

    def test_apt_update_runs_apt_get_update_as_root(self):
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = type("R", (), {
                "success": True, "output": "", "returncode": 0,
            })()
            result = helper.process_request(
                {"version": 1, "action": "apt-update", "nonce": _nonce()},
                stream=io.StringIO(),
            )
        self.assertTrue(result["ok"])
        command = run.call_args.args[1]
        self.assertEqual(command[0], "/usr/bin/apt-get")
        self.assertEqual(command[1], "update")

    def test_events_carry_nonce_and_increasing_sequence(self):
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._run_streaming") as run,
            patch("appector.helper.syslog.syslog"),
            patch("appector.helper.syslog.openlog"),
        ):
            run.return_value = type("R", (), {
                "success": True, "output": "", "returncode": 0,
            })()
            stream = io.StringIO()
            helper.process_request(
                {"version": 1, "action": "apt-update", "nonce": _nonce()},
                stream=stream,
            )
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([event["seq"] for event in events], [1, 2])
        self.assertTrue(all(event["nonce"] == _nonce() for event in events))

    def test_rejection_echoes_the_nonce_and_sequence(self):
        stream = io.StringIO()
        helper.process_request(
            {"version": 1, "action": "nope", "nonce": _nonce()}, stream=stream
        )
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(events[-1]["seq"], 1)
        self.assertEqual(events[-1]["nonce"], _nonce())

    def test_rejection_without_a_parseable_nonce_omits_it(self):
        stream = io.StringIO()
        helper.process_request(
            {"version": 1, "action": "nope", "nonce": "bad"}, stream=stream
        )
        event = json.loads(stream.getvalue().splitlines()[-1])
        self.assertEqual(event["seq"], 1)
        self.assertNotIn("nonce", event)

    def test_apt_update_without_apt_get_fails_cleanly(self):
        with patch("appector.helper.shutil.which", return_value=None):
            result = helper.process_request(
                {"version": 1, "action": "apt-update", "nonce": _nonce()},
                stream=io.StringIO(),
            )
        self.assertFalse(result["ok"])
        self.assertIn("apt-get", result["message"])


class HelperStdinLimitTests(unittest.TestCase):
    """S-08: the helper reads at most 1 MiB of request before parsing."""

    def _run_main(self, payload):
        stdin = SimpleNamespace(buffer=io.BytesIO(payload))
        stdout = io.StringIO()
        with (
            patch("appector.helper.os.geteuid", return_value=0),
            patch("appector.helper.sys.stdin", stdin),
            patch("appector.helper.sys.stdout", stdout),
        ):
            returncode = helper.main(["apt-update"])
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        return returncode, events

    def test_oversized_request_is_rejected_before_parsing(self):
        payload = b"{" + b" " * (helper.MAX_REQUEST_BYTES + 10)
        returncode, events = self._run_main(payload)
        self.assertEqual(returncode, 1)
        self.assertFalse(events[-1]["ok"])
        self.assertIn("1 MiB", events[-1]["message"])

    def test_normal_request_is_still_accepted(self):
        payload = json.dumps(
            {"version": 1, "action": "apt-update", "nonce": _nonce()}
        ).encode("utf-8")
        with patch("appector.helper.shutil.which", return_value=None):
            returncode, events = self._run_main(payload)
        # No apt-get here, but the request was parsed, not rejected for size.
        self.assertEqual(events[0]["type"], "start")
        self.assertNotIn("1 MiB", events[-1]["message"])
        self.assertEqual(returncode, 1)


class HelperDeadlineTests(unittest.TestCase):
    """HELPER_TIMEOUT: a stalled helper is killed and reported."""

    def test_stalled_helper_is_stopped_at_the_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "stall-helper"
            script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
            script.chmod(0o755)
            spawned = []
            real_popen = helper_client.subprocess.Popen

            def capture_popen(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                spawned.append(process)
                return process
            with (
                patch.object(helper_client, "helper_path", return_value=script),
                # The override is the documented developer path and skips
                # the installed-helper ownership/mode verification.
                patch.dict(os.environ, {"APECTOR_HELPER": str(script)}),
                patch.object(helper_client, "HELPER_TIMEOUT", 0.2),
                patch.object(helper_client.os, "geteuid", return_value=0),
                patch.object(
                    helper_client.subprocess, "Popen", side_effect=capture_popen
                ),
            ):
                started = time.monotonic()
                with self.assertRaises(
                    helper_client.HelperProtocolError
                ) as caught:
                    helper_client.run_helper("apt-update")
                elapsed = time.monotonic() - started
        self.assertIn("did not finish", str(caught.exception))
        self.assertLess(elapsed, 10)
        # The deadline must actually stop the stalled helper, not merely
        # report it: its process is reaped and gone once the session returns.
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].returncode)
        with self.assertRaises(ProcessLookupError):
            os.kill(spawned[0].pid, 0)


class MetadataGateTests(unittest.TestCase):
    """META-1: root re-queries dpkg metadata before changing packages."""

    def test_essential_package_is_refused(self):
        with patch(
            "appector.apt_metadata.get_apt_metadata_map",
            return_value={
                "demo-pkg": {
                    "essential": "yes", "priority": "optional", "section": "admin"
                }
            },
        ):
            ok, message = helper._metadata_gate(["demo-pkg"])
        self.assertFalse(ok)
        self.assertIn("Essential", message)

    def test_required_priority_is_refused(self):
        with patch(
            "appector.apt_metadata.get_apt_metadata_map",
            return_value={
                "demo-pkg": {
                    "essential": "no", "priority": "required", "section": "admin"
                }
            },
        ):
            ok, message = helper._metadata_gate(["demo-pkg"])
        self.assertFalse(ok)
        self.assertIn("required", message)

    def test_unanswerable_query_fails_closed(self):
        from appector.apt_metadata import MetadataUnavailable

        with patch(
            "appector.apt_metadata.get_apt_metadata_map",
            side_effect=MetadataUnavailable("dpkg-query is missing"),
        ):
            ok, message = helper._metadata_gate(["demo-pkg"])
        self.assertFalse(ok)
        self.assertIn("nothing was changed", message)

    def test_package_dpkg_does_not_describe_falls_back_to_static_lists(self):
        with patch(
            "appector.apt_metadata.get_apt_metadata_map", return_value={}
        ):
            ok, message = helper._metadata_gate(["demo-pkg"])
        self.assertTrue(ok)
        self.assertEqual(message, "")

    def test_strict_query_raises_when_dpkg_cannot_run(self):
        from appector import apt_metadata

        with patch("appector.apt_metadata.subprocess.run",
                   side_effect=OSError("no dpkg")):
            with self.assertRaises(apt_metadata.MetadataUnavailable):
                apt_metadata.get_apt_metadata_map(["demo-pkg"], strict=True)
            self.assertEqual(apt_metadata.get_apt_metadata_map(["demo-pkg"]), {})

    def test_upgrade_of_an_important_package_is_not_gated(self):
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt", return_value=(0, "", [])),
            patch("appector.helper._metadata_gate") as gate,
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=True, output="", returncode=0
            )
            result = helper.handle_apt_upgrade(
                {
                    "packages": ["demo-pkg"],
                    "plan": _plan(action="apt-upgrade", removed=()),
                },
                None,
            )
        self.assertTrue(result["ok"])
        gate.assert_not_called()

    def test_autoremove_refuses_before_running_anything(self):
        plan = _plan(action="autoremove", removed=("demo-pkg",))
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["demo-pkg"])),
            patch(
                "appector.apt_metadata.get_apt_metadata_map",
                return_value={
                    "demo-pkg": {
                        "essential": "yes", "priority": "optional",
                        "section": "admin"
                    }
                },
            ),
            patch("appector.helper._run_streaming") as run,
        ):
            result = helper.handle_apt_autoremove({"plan": plan}, None)
        self.assertFalse(result["ok"])
        self.assertIn("Essential", result["message"])
        run.assert_not_called()

    def test_remove_apt_refuses_before_running_anything(self):
        plan = _plan()
        request = {
            "packages": ["demo-pkg"],
            "plan": plan,
            "purge": False,
        }
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["demo-pkg"])),
            patch(
                "appector.apt_metadata.get_apt_metadata_map",
                return_value={
                    "demo-pkg": {
                        "essential": "yes", "priority": "optional",
                        "section": "admin"
                    }
                },
            ),
            patch("appector.helper._run_streaming") as run,
        ):
            result = helper.handle_remove_apt(request, None)
        self.assertFalse(result["ok"])
        self.assertIn("Essential", result["message"])
        run.assert_not_called()


class SnapUpdateHandlerTests(unittest.TestCase):
    """G-06: a snap update runs as root in the helper, not as the user."""

    def test_snap_update_refreshes_the_requested_packages(self):
        request = {"packages": ["browser", "code"]}
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=True, returncode=0, output=""
            )
            result = helper.handle_snap_update(request, None)
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Updated.")
        self.assertEqual(
            run.call_args.args[1],
            ["/usr/bin/snap", "refresh", "--", "browser", "code"],
        )

    def test_snap_update_failure_is_a_mapped_sentence(self):
        request = {"packages": ["browser"]}
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.helper._run_streaming") as run,
        ):
            run.return_value = SimpleNamespace(
                success=False,
                returncode=1,
                output="error: access denied (try with sudo)\nmore output",
            )
            result = helper.handle_snap_update(request, None)
        self.assertFalse(result["ok"])
        self.assertIn("access denied", result["message"])
        self.assertNotIn("more output", result["message"])


class InstallSourceRestrictionTests(unittest.TestCase):
    """S-09: install-deb only accepts the invoking user's own files."""

    def _install(self, source):
        result = helper.process_request(
            _install_deb_request([{
                "path": str(source),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }]),
            stream=io.StringIO(),
        )
        return result

    def test_source_owned_by_another_user_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "demo.deb"
            source.write_bytes(b"reviewed")
            with (
                patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch(
                    "appector.helper._target_user",
                    return_value=SimpleNamespace(
                        pw_uid=os.getuid() + 1, pw_dir="/home/someone-else"
                    ),
                ),
                patch("appector.helper._run_streaming"),
            ):
                result = self._install(source)
        self.assertFalse(result["ok"])
        self.assertIn("not owned by the invoking user", result["message"])

    def test_source_outside_allowed_roots_is_refused(self):
        root = Path(tempfile.mkdtemp(prefix="appector-src-", dir=Path(__file__).parent))
        staging = Path(tempfile.mkdtemp(prefix="appector-staging-"))
        try:
            source = root / "demo.deb"
            source.write_bytes(b"reviewed")
            with (
                patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT", staging),
                patch(
                    "appector.helper._target_user",
                    return_value=SimpleNamespace(
                        pw_uid=os.getuid(), pw_dir="/home/current-user"
                    ),
                ),
                patch("appector.helper._run_streaming"),
            ):
                result = self._install(source)
        finally:
            shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(staging, ignore_errors=True)
        self.assertFalse(result["ok"])
        self.assertIn("outside the invoking user's home", result["message"])


class HelperVerificationTests(unittest.TestCase):
    """HELPER-1: a helper others can edit is never executed."""

    def test_group_or_world_writable_helper_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "appector-helper"
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            script.chmod(0o777)
            with (
                patch.object(helper_client, "helper_path", return_value=script),
                patch.dict(os.environ, {"APECTOR_HELPER": ""}),
            ):
                with self.assertRaises(helper_client.HelperUnavailable) as caught:
                    helper_client.require_helper()
        self.assertIn("Refusing to run", str(caught.exception))
        self.assertIn("writable", str(caught.exception))


class HelperJournalTests(unittest.TestCase):
    """S-06: one syslog line per executed handler."""

    def test_executed_handler_is_journalled(self):
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._run_streaming") as run,
            patch("appector.helper.syslog.syslog") as journal,
            patch("appector.helper.syslog.openlog"),
            patch.dict(os.environ, {"PKEXEC_UID": "1000"}),
        ):
            run.return_value = type("R", (), {
                "success": True, "output": "", "returncode": 0,
            })()
            helper.process_request(
                {"version": 1, "action": "apt-update", "nonce": _nonce()},
                stream=io.StringIO(),
            )
        line = journal.call_args.args[1]
        self.assertIn("action=apt-update", line)
        self.assertIn("ok=yes", line)
        self.assertIn("uid=1000", line)

    def test_rejected_request_is_not_journalled_as_executed(self):
        with (
            patch("appector.helper.syslog.syslog") as journal,
            patch("appector.helper.syslog.openlog"),
        ):
            helper.process_request(
                {"version": 1, "action": "not-an-action", "nonce": _nonce()},
                stream=io.StringIO(),
            )
        journal.assert_not_called()


class HelperClientTests(unittest.TestCase):
    def test_helper_unavailable_raises_with_instructions(self):
        with patch.object(
            helper_client, "helper_path", return_value=None
        ):
            with self.assertRaises(helper_client.HelperUnavailable) as caught:
                helper_client.require_helper()
        self.assertIn("appector-helper", str(caught.exception))

    def test_foreign_nonce_ends_the_session(self):
        """S-04: a spoofed event is a protocol violation, not noise."""
        fake = self._fake_helper_process(
            output_lines=[
                json.dumps({"type": "output", "nonce": "f" * 32, "seq": 1,
                            "line": "noise"}),
            ]
        )
        with patch.object(helper_client, "require_helper", return_value=Path("/x")):
            with patch("appector.helper_client.subprocess.Popen", return_value=fake):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    with self.assertRaises(helper_client.HelperProtocolError) as caught:
                        helper_client.run_helper("remove-snap",
                                                 packages=["browser"])
        self.assertIn("nonce", str(caught.exception))

    def test_sequence_gap_ends_the_session(self):
        fake = self._fake_helper_process(
            output_lines=[
                json.dumps({"type": "start", "nonce": "a" * 32, "seq": 1,
                            "action": "remove-snap"}),
                json.dumps({"type": "output", "nonce": "a" * 32, "seq": 3,
                            "line": "skipped one"}),
            ]
        )
        with (
            patch("secrets.token_hex", return_value="a" * 32),
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
        ):
            with self.assertRaises(helper_client.HelperProtocolError) as caught:
                helper_client.run_helper("remove-snap", packages=["browser"])
        self.assertIn("sequence broke", str(caught.exception))

    def test_unsequenced_events_point_at_an_old_package(self):
        fake = self._fake_helper_process(
            output_lines=[
                json.dumps({"type": "start", "nonce": "a" * 32,
                            "action": "remove-snap"}),
            ]
        )
        with (
            patch("secrets.token_hex", return_value="a" * 32),
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
        ):
            with self.assertRaises(helper_client.HelperProtocolError) as caught:
                helper_client.run_helper("remove-snap", packages=["browser"])
        self.assertIn("older than this version", str(caught.exception))

    @staticmethod
    def _fake_helper_process(output_lines):
        import io as _io

        class FakeProcess:
            def __init__(self):
                self.stdin = _io.StringIO()
                self.stdout = _io.StringIO("\n".join(output_lines) + "\n")
                self.stderr = _io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        return FakeProcess()

    def test_denied_newer_action_points_at_a_package_upgrade(self):
        class FakeProcess:
            def __init__(self):
                import io as _io

                self.stdin = _io.StringIO()
                self.stdout = _io.StringIO("")
                self.stderr = _io.StringIO(
                    "Error executing command as another user: Not authorized\n"
                )
                self.returncode = 126

            def wait(self, timeout=None):
                return 126

            def kill(self):
                pass

        with patch.object(helper_client, "require_helper", return_value=Path("/x")):
            with patch("appector.helper_client.subprocess.Popen",
                       return_value=FakeProcess()):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    with self.assertRaises(
                        helper_client.HelperProtocolError
                    ) as caught:
                        helper_client.run_helper("apt-update")
        message = str(caught.exception)
        self.assertIn("apt-update", message)
        self.assertIn("upgrade the appector package", message.lower())

    def test_cancelled_prompt_is_not_blamed_on_an_old_package(self):
        class FakeProcess:
            def __init__(self):
                import io as _io

                self.stdin = _io.StringIO()
                self.stdout = _io.StringIO("")
                self.stderr = _io.StringIO(
                    "Error executing command as another user: Request dismissed\n"
                )
                self.returncode = 126

            def wait(self, timeout=None):
                return 126

            def kill(self):
                pass

        with patch.object(helper_client, "require_helper", return_value=Path("/x")):
            with patch("appector.helper_client.subprocess.Popen",
                       return_value=FakeProcess()):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    with self.assertRaises(
                        helper_client.HelperProtocolError
                    ) as caught:
                        helper_client.run_helper("apt-update")
        message = str(caught.exception)
        self.assertIn("cancelled", message)
        self.assertNotIn("older", message)
        self.assertNotIn("Upgrade the Appector package", message)

    def test_apt_update_sends_the_apt_update_action(self):
        with patch.object(helper_client, "run_helper", return_value="sent") as send:
            helper_client.apt_update()
        send.assert_called_once_with("apt-update", output_callback=None)

    def test_pkexec_argv_carries_env_for_older_runner(self):
        """S5 acceptance: the client passes the helper path through pkexec."""
        captured = {}

        class FakeProcess:
            def __init__(self):
                import io as _io

                self.stdin = _io.StringIO()
                self.stdout = _io.StringIO(
                    json.dumps({"type": "result", "nonce": "a" * 32,
                                "seq": 1, "ok": True, "message": "done"})
                    + "\n"
                )
                self.stderr = _io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        def fake_popen(command, **kwargs):
            captured["command"] = command
            return FakeProcess()

        with (
            patch("os.geteuid", return_value=1000),
            patch("secrets.token_hex", return_value="a" * 32),
            patch.object(helper_client, "require_helper",
                         return_value=Path("/usr/lib/appector/appector-helper")),
        ):
            with patch("appector.helper_client.subprocess.Popen",
                       side_effect=fake_popen):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    result = helper_client.run_helper(
                        "remove-snap", packages=["browser"]
                    )
        self.assertTrue(result.ok)
        self.assertEqual(
            captured["command"],
            ["/usr/bin/pkexec", "/usr/lib/appector/appector-helper", "remove-snap"],
        )


class Phase6ActionValidationTests(unittest.TestCase):
    """restore-conffiles / undo-last-operation / enable-apt-repo (6.4e/f/g).

    These three actions were added to the protocol in Phase 6; their
    requests must validate like every other mutation — a plan is
    mandatory, its action must match, and hostile fields are refused
    before anything privileged runs.
    """

    def _restore_request(self, plan=None, **overrides):
        plan = plan or _plan(action="restore-conffiles",
                             package_ids=("demo-pkg",), removed=())
        request = {
            "version": 1,
            "action": "restore-conffiles",
            "nonce": _nonce(),
            "packages": ["demo-pkg"],
            "plan": {
                "action": plan.action,
                "package_ids": plan.package_ids,
                "removed_preview": plan.removed_preview,
                "text": "",
                "plan_hash": plan.plan_hash,
            },
            "plan_hash": plan.plan_hash,
        }
        request.update(overrides)
        return request

    def test_a_valid_restore_conffiles_request_passes(self):
        normalized = validate_request(self._restore_request())
        self.assertEqual(normalized["packages"], ["demo-pkg"])
        self.assertEqual(normalized["plan"].action, "restore-conffiles")

    def test_a_restore_conffiles_plan_must_match_the_packages(self):
        other = _plan(action="restore-conffiles", package_ids=("other-pkg",),
                      removed=())
        with self.assertRaises(RequestError) as caught:
            validate_request(self._restore_request(plan=other))
        self.assertIn("do not match", str(caught.exception))

    def test_a_restore_conffiles_plan_must_not_preview_removals(self):
        plan = _plan(action="restore-conffiles", package_ids=("demo-pkg",),
                     removed=("demo-pkg",))
        with self.assertRaises(RequestError):
            validate_request(self._restore_request(plan=plan))

    def test_a_restore_conffiles_backup_dir_must_be_under_the_root(self):
        with (
            patch("appector.residual.backup_root_dir",
                  return_value=Path("/var/backups/appector/0")),
        ):
            with self.assertRaises(RequestError):
                validate_request(
                    self._restore_request(backup_dir="/etc/evil")
                )
            normalized = validate_request(
                self._restore_request(
                    backup_dir="/var/backups/appector/0/20261220-1"
                )
            )
        self.assertEqual(
            normalized["backup_dir"], "/var/backups/appector/0/20261220-1"
        )

    def test_an_undo_request_validates_and_binds_its_plan(self):
        plan = _plan(action="undo-last-operation", package_ids=("demo-pkg",),
                     removed=())
        request = self._restore_request(
            plan=plan, action="undo-last-operation"
        )
        normalized = validate_request(request)
        self.assertEqual(normalized["plan"].action, "undo-last-operation")

        wrong = _plan(action="restore-conffiles", package_ids=("demo-pkg",),
                      removed=())
        with self.assertRaises(RequestError):
            validate_request(self._restore_request(plan=wrong,
                                                   action="undo-last-operation"))

    def test_an_undo_plan_must_name_the_packages(self):
        plan = _plan(action="undo-last-operation", package_ids=("other",),
                     removed=())
        with self.assertRaises(RequestError):
            validate_request(
                self._restore_request(plan=plan, action="undo-last-operation")
            )

    def test_enable_apt_repo_validates_with_its_options(self):
        repo = "https://example.com/deb"
        plan = _plan(action="enable-apt-repo", package_ids=(repo,), removed=())
        request = {
            "version": 1,
            "action": "enable-apt-repo",
            "nonce": _nonce(),
            "options": {"repo_url": repo, "keyring_url": repo + "/key.asc"},
            "plan": {
                "action": plan.action,
                "package_ids": plan.package_ids,
                "removed_preview": plan.removed_preview,
                "text": "",
                "plan_hash": plan.plan_hash,
            },
            "plan_hash": plan.plan_hash,
        }
        normalized = validate_request(request)
        self.assertEqual(normalized["repo_url"], repo)
        self.assertEqual(normalized["keyring_url"], repo + "/key.asc")

    def test_enable_apt_repo_refuses_a_non_https_url(self):
        for url in ("http://example.com/deb", "ftp://example.com/deb",
                    "https://example.com/deb evil", "https://exa mple.com"):
            with self.subTest(url=url):
                plan = _plan(action="enable-apt-repo", package_ids=(url,),
                             removed=())
                request = {
                    "version": 1,
                    "action": "enable-apt-repo",
                    "nonce": _nonce(),
                    "options": {"repo_url": url},
                    "plan": {
                        "action": plan.action,
                        "package_ids": plan.package_ids,
                        "removed_preview": plan.removed_preview,
                        "text": "",
                        "plan_hash": plan.plan_hash,
                    },
                    "plan_hash": plan.plan_hash,
                }
                with self.assertRaises(RequestError):
                    validate_request(request)

    def test_enable_apt_repo_refuses_a_newline_injection(self):
        repo = "https://example.com/deb\nOptions foo=bar"
        plan = _plan(action="enable-apt-repo", package_ids=(repo,), removed=())
        request = {
            "version": 1,
            "action": "enable-apt-repo",
            "nonce": _nonce(),
            "options": {"repo_url": repo},
            "plan": {
                "action": plan.action,
                "package_ids": plan.package_ids,
                "removed_preview": plan.removed_preview,
                "text": "",
                "plan_hash": plan.plan_hash,
            },
            "plan_hash": plan.plan_hash,
        }
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_enable_apt_repo_plan_must_name_the_same_url(self):
        repo = "https://example.com/deb"
        plan = _plan(action="enable-apt-repo",
                     package_ids=("https://evil.example/x",), removed=())
        request = {
            "version": 1,
            "action": "enable-apt-repo",
            "nonce": _nonce(),
            "options": {"repo_url": repo},
            "plan": {
                "action": plan.action,
                "package_ids": plan.package_ids,
                "removed_preview": plan.removed_preview,
                "text": "",
                "plan_hash": plan.plan_hash,
            },
            "plan_hash": plan.plan_hash,
        }
        with self.assertRaises(RequestError) as caught:
            validate_request(request)
        self.assertIn("repository", str(caught.exception))

    def test_unknown_options_are_still_refused_everywhere(self):
        request = _request()
        request["options"] = {"surprise": True}
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_options_are_not_accepted_for_actions_without_them(self):
        request = _request()
        request["options"] = {"skip_unreadable_backup": True}
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_purge_options_still_validate(self):
        plan = _plan(action="purge", package_ids=("demo-pkg",),
                     removed=("demo-pkg",))
        request = _request_with_plan(
            plan, action="purge-residual", purge=True,
            options={"skip_unreadable_backup": True},
        )
        normalized = validate_request(request)
        self.assertTrue(normalized["skip_unreadable_backup"])


class _PurgeBackupFixture(unittest.TestCase):
    """A root-owned backup tree in a temp directory, with the conffile
    allowlist relaxed to the temp tree so the handler can run unprivileged."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.backup_root = self.root / "backups"
        self.backup_root.mkdir()

        root_patcher = patch(
            "appector.residual.backup_root_dir", return_value=self.backup_root
        )
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

        allow_patcher = patch(
            "appector.residual._is_allowlisted_system_path",
            side_effect=lambda path: Path(path).is_relative_to(self.root),
        )
        allow_patcher.start()
        self.addCleanup(allow_patcher.stop)

    def make_backup(self, name="20261220-1", packages=("demo-pkg",),
                    status="complete", extra_files=()):
        backup_dir = self.backup_root / name
        (backup_dir / "files").mkdir(parents=True)
        conffile = self.root / "etc" / "demo.conf"
        conffile.parent.mkdir(parents=True, exist_ok=True)
        conffile.write_text("live=changed\n", encoding="utf-8")
        (backup_dir / "files" / "demo.conf").write_text(
            "live=original\n", encoding="utf-8"
        )
        manifest = {
            "status": status,
            "packages": list(packages),
            "files": [
                {
                    "path": str(conffile),
                    "packages": list(packages),
                    "backup": "files/demo.conf",
                },
                *extra_files,
            ],
        }
        (backup_dir / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        return backup_dir, conffile


class RestoreConffilesHandlerTests(_PurgeBackupFixture):
    def test_the_handler_restores_from_the_named_backup(self):
        backup_dir, conffile = self.make_backup()
        result = helper.handle_restore_conffiles(
            {"packages": ["demo-pkg"], "backup_dir": str(backup_dir)}, None
        )
        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(conffile.read_text(), "live=original\n")

    def test_the_handler_falls_back_to_the_latest_backup(self):
        backup_dir, conffile = self.make_backup()
        with patch(
            "appector.residual._find_latest_backup_with_packages",
            return_value=backup_dir,
        ):
            result = helper.handle_restore_conffiles(
                {"packages": ["demo-pkg"]}, None
            )
        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(conffile.read_text(), "live=original\n")

    def test_no_backup_for_the_packages_is_reported(self):
        with patch(
            "appector.residual._find_latest_backup_with_packages",
            return_value=None,
        ):
            result = helper.handle_restore_conffiles(
                {"packages": ["demo-pkg"]}, None
            )
        self.assertFalse(result["ok"])
        self.assertIn("No pre-purge backup", result["message"])

    def test_an_incomplete_backup_is_refused(self):
        backup_dir, conffile = self.make_backup(status="partial")
        result = helper.handle_restore_conffiles(
            {"packages": ["demo-pkg"], "backup_dir": str(backup_dir)}, None
        )
        self.assertFalse(result["ok"])
        self.assertIn("incomplete", result["message"])
        self.assertEqual(conffile.read_text(), "live=changed\n")

    def test_a_traversal_backup_path_is_refused(self):
        backup_dir, _conffile = self.make_backup()
        manifest_path = backup_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["backup"] = "../../etc/passwd"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = helper.handle_restore_conffiles(
            {"packages": ["demo-pkg"], "backup_dir": str(backup_dir)}, None
        )
        self.assertFalse(result["ok"])
        self.assertIn("unsafe backup path", result["message"])

    def test_a_backup_dir_outside_the_root_is_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        result = helper.handle_restore_conffiles(
            {"packages": ["demo-pkg"], "backup_dir": str(outside)}, None
        )
        self.assertFalse(result["ok"])
        self.assertIn("must be under", result["message"])

    def test_the_undo_handler_uses_the_latest_backup(self):
        backup_dir, conffile = self.make_backup()
        with patch(
            "appector.residual._find_latest_backup_with_packages",
            return_value=backup_dir,
        ):
            result = helper.handle_undo_last_operation(
                {"packages": ["demo-pkg"]}, None
            )
        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(conffile.read_text(), "live=original\n")

    def test_the_undo_handler_reports_a_missing_backup(self):
        with patch(
            "appector.residual._find_latest_backup_with_packages",
            return_value=None,
        ):
            result = helper.handle_undo_last_operation(
                {"packages": ["demo-pkg"]}, None
            )
        self.assertFalse(result["ok"])
        self.assertIn("No previous backup", result["message"])


class EnableAptRepoHandlerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.sources = self.root / "sources.list.d"
        self.keyrings = self.root / "keyrings"
        for name, value in (
            ("APT_SOURCES_DIR", self.sources),
            ("APT_KEYRINGS_DIR", self.keyrings),
        ):
            patcher = patch.object(helper, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_repository_without_a_keyring_writes_one_source_line(self):
        request = {
            "action": "enable-apt-repo",
            "repo_url": "https://example.com/deb",
        }
        result = helper.handle_enable_apt_repo(request, None)
        self.assertTrue(result["ok"], result["message"])
        line = (self.sources / "appector-extra.list").read_text()
        self.assertEqual(line, "deb https://example.com/deb stable main\n")

    def test_a_keyring_is_written_before_the_source_line(self):
        request = {
            "action": "enable-apt-repo",
            "repo_url": "https://example.com/deb",
            "keyring_url": "https://example.com/key.asc",
        }
        with patch(
            "appector.helper._download_keyring",
            return_value=(b"key-bytes", None),
        ):
            result = helper.handle_enable_apt_repo(request, None)
        self.assertTrue(result["ok"], result["message"])
        keyring = self.keyrings / "appector-https___example.com_deb.gpg"
        self.assertTrue(keyring.is_file())
        line = (self.sources / "appector-extra.list").read_text()
        self.assertIn(f"[signed-by={keyring}]", line)
        self.assertIn("https://example.com/deb", line)

    def test_a_failed_keyring_download_writes_nothing(self):
        request = {
            "action": "enable-apt-repo",
            "repo_url": "https://example.com/deb",
            "keyring_url": "https://example.com/key.asc",
        }
        with patch(
            "appector.helper._download_keyring",
            return_value=(None, "download failed"),
        ):
            result = helper.handle_enable_apt_repo(request, None)
        self.assertFalse(result["ok"])
        self.assertFalse(self.sources.exists())

    def test_the_handler_refuses_a_non_https_url(self):
        request = {"action": "enable-apt-repo", "repo_url": "http://x/y"}
        with self.assertRaises(helper.RequestError):
            helper.handle_enable_apt_repo(request, None)

    def test_the_handler_refuses_a_wrong_action(self):
        request = {"action": "purge-residual", "repo_url": "https://x/y"}
        with self.assertRaises(helper.RequestError):
            helper.handle_enable_apt_repo(request, None)


class Phase6ClientWrapperTests(unittest.TestCase):
    """The client wrappers send what the helper validates."""

    def test_restore_conffiles_sends_the_backup_dir(self):
        plan = Plan(action="restore-conffiles", package_ids=["demo-pkg"])
        with patch.object(helper_client, "run_helper") as run:
            helper_client.restore_conffiles(
                ["demo-pkg"], plan, backup_dir="/var/backups/appector/0/x"
            )
        kwargs = run.call_args.kwargs
        self.assertEqual(run.call_args.args[0], "restore-conffiles")
        self.assertEqual(kwargs["packages"], ["demo-pkg"])
        self.assertIs(kwargs["plan"], plan)
        self.assertEqual(kwargs["backup_dir"], "/var/backups/appector/0/x")

    def test_undo_last_operation_sends_its_plan(self):
        plan = Plan(action="undo-last-operation", package_ids=["demo-pkg"])
        with patch.object(helper_client, "run_helper") as run:
            helper_client.undo_last_operation(["demo-pkg"], plan)
        self.assertEqual(run.call_args.args[0], "undo-last-operation")
        self.assertEqual(run.call_args.kwargs["packages"], ["demo-pkg"])
        self.assertIs(run.call_args.kwargs["plan"], plan)

    def test_enable_apt_repo_binds_the_reviewed_url(self):
        with patch.object(helper_client, "run_helper") as run:
            helper_client.enable_apt_repo(
                "https://example.com/deb", "https://example.com/key.asc"
            )
        kwargs = run.call_args.kwargs
        self.assertEqual(run.call_args.args[0], "enable-apt-repo")
        plan = kwargs["plan"]
        self.assertEqual(plan.action, "enable-apt-repo")
        self.assertEqual(plan.package_ids, ["https://example.com/deb"])
        self.assertEqual(plan.removed_preview, [])
        self.assertEqual(
            kwargs["options"],
            {"repo_url": "https://example.com/deb",
             "keyring_url": "https://example.com/key.asc"},
        )

    def test_enable_apt_repo_omits_a_missing_keyring(self):
        with patch.object(helper_client, "run_helper") as run:
            helper_client.enable_apt_repo("https://example.com/deb")
        self.assertEqual(
            run.call_args.kwargs["options"], {"repo_url": "https://example.com/deb"}
        )


if __name__ == "__main__":
    unittest.main()
