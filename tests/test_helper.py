"""Helper protocol and validation tests (ADR-0003, S6 acceptance).

The helper's validation runs unprivileged here: hostile requests must be
rejected before any subprocess executes. Execution paths are exercised with
fakes; the real privileged run happens in the VM integration job.
"""

import hashlib
import io
import json
import os
import tempfile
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

    def test_purge_flag_must_be_bool(self):
        normalized = validate_request(_request(purge=True))
        self.assertTrue(normalized["purge"])

    def test_snap_names_use_their_own_grammar(self):
        request = _request(action="remove-snap")
        request["packages"] = ["firefox"]
        del request["plan"]
        del request["plan_hash"]
        normalized = validate_request(request)
        self.assertEqual(normalized["packages"], ["firefox"])
        request["packages"] = ["--dangerous"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_flatpak_refs_use_their_own_grammar(self):
        request = _request(action="remove-flatpak-system")
        request["packages"] = ["org.gimp.GIMP"]
        del request["plan"]
        del request["plan_hash"]
        normalized = validate_request(request)
        self.assertEqual(normalized["packages"], ["org.gimp.GIMP"])
        request["packages"] = ["-x"]
        with self.assertRaises(RequestError):
            validate_request(request)

    def test_install_deb_file_entries_are_strict(self):
        def deb_request(files):
            request = _request(action="install-deb")
            for key in ("packages", "plan", "plan_hash", "purge"):
                request.pop(key, None)
            request["files"] = files
            return request

        good = [{"path": "/home/u/x.deb", "sha256": "c" * 64}]
        self.assertEqual(validate_request(deb_request(good))["files"], good)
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
                    validate_request(deb_request(bad))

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

    def test_purge_removal_backs_up_before_execution(self):
        request = _request(purge=True)
        fake_run = SimpleNamespace(success=True, output="Purged.", returncode=0)
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "Purg demo-pkg", ["demo-pkg"])),
            patch("appector.helper._critical_apt_gate",
                  return_value=(True, "")),
            patch("appector.helper.get_apt_metadata_map",
                  return_value={"demo-pkg": {"essential": "no",
                                             "priority": "optional",
                                             "section": "misc"}}),
            patch("appector.helper._target_user", return_value=None),
            patch("appector.residual._backup_residual_conffiles",
                  return_value=(Path("/tmp/appector-purge-backup"), 2)) as backup,
            patch("appector.helper._run_streaming",
                  return_value=fake_run) as run,
        ):
            result, events = self._run(request)
        backup.assert_called_once()
        run.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertIn("backup", [event["type"] for event in events])

    def test_autoremove_uses_apt_command_options(self):
        plan = _plan(action="autoremove", package_ids=[], removed=[])
        request = _request(
            action="apt-autoremove",
            packages=[],
            purge=False,
        )
        request["plan"] = {
            "action": plan.action,
            "package_ids": [],
            "removed_preview": [],
            "text": "",
            "plan_hash": plan.plan_hash,
        }
        request["plan_hash"] = plan.plan_hash
        fake_run = SimpleNamespace(success=True, output="Autoremoved.", returncode=0)
        with (
            patch("appector.helper.shutil.which", return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "Remv leaf-pkg", ["leaf-pkg"])),
            patch("appector.helper._critical_apt_gate",
                  return_value=(True, "")),
            patch("appector.helper._run_streaming",
                  return_value=fake_run) as run,
        ):
            result, _events = self._run(request)
        self.assertTrue(result["ok"])
        command = run.call_args.args[1]
        self.assertIn("autoremove", command)
        self.assertIn("Dpkg::Options::=--force-confold", command)
        self.assertIn("Dpkg::Options::=--force-confdef", command)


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
            ):
                stream = io.StringIO()
                result = helper.process_request(
                    {
                        "version": 1,
                        "action": "install-deb",
                        "nonce": _nonce(),
                        "files": [
                            {"path": str(original), "sha256": reviewed_hash}
                        ],
                    },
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
                patch("appector.helper._run_streaming") as run,
            ):
                run_result = type("R", (), {
                    "success": True, "output": "installed", "returncode": 0,
                })()
                run.return_value = run_result
                stream = io.StringIO()
                result = helper.process_request(
                    {
                        "version": 1,
                        "action": "install-deb",
                        "nonce": _nonce(),
                        "files": [{"path": str(source), "sha256": reviewed_hash}],
                    },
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


def _make_reflective_process(result_message, ok=True, extra_events=()):
    """Return a fake Popen-like object that:

    - reads the JSON request from stdin to extract the nonce, and
    - emits *extra_events* followed by a result event, each tagged with
      the correct nonce and a monotonically increasing seq counter.

    This satisfies the S-04 nonce + sequence enforcement in helper_client
    without requiring tests to know the nonce generated by run_helper.
    """
    import io as _io

    class _ReflectiveStdin:
        """Writable StringIO that captures whatever run_helper writes."""

        def __init__(self):
            self._buf = _io.StringIO()

        def write(self, data):
            self._buf.write(data)

        def close(self):
            pass

        def read_nonce(self):
            text = self._buf.getvalue().strip()
            if not text:
                return None
            try:
                return json.loads(text).get("nonce")
            except json.JSONDecodeError:
                return None

    class _ReflectiveStdout:
        """Readable that lazily builds its content from the sibling stdin."""

        def __init__(self, stdin_obj, extra_events, result_message, ok):
            self._stdin = stdin_obj
            self._extra = list(extra_events)
            self._msg = result_message
            self._ok = ok
            self._lines = None

        def _build(self):
            nonce = self._stdin.read_nonce()
            lines = []
            for seq, ev in enumerate(self._extra, start=1):
                ev_copy = dict(ev)
                ev_copy["nonce"] = nonce
                ev_copy["seq"] = seq
                lines.append(json.dumps(ev_copy))
            seq_result = len(self._extra) + 1
            lines.append(json.dumps({
                "type": "result",
                "nonce": nonce,
                "seq": seq_result,
                "ok": self._ok,
                "message": self._msg,
            }))
            self._lines = iter(lines)

        def __iter__(self):
            if self._lines is None:
                self._build()
            return self

        def __next__(self):
            if self._lines is None:
                self._build()
            return next(self._lines) + "\n"

        def read(self):
            return ""

        def close(self):
            pass

    class ReflectiveProcess:
        def __init__(self):
            self.stdin = _ReflectiveStdin()
            self.stdout = _ReflectiveStdout(
                self.stdin, extra_events, result_message, ok
            )
            self.stderr = _io.StringIO("")
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    return ReflectiveProcess()


class HelperClientTests(unittest.TestCase):
    def test_helper_unavailable_raises_with_instructions(self):
        with patch.object(
            helper_client, "helper_path", return_value=None
        ):
            with self.assertRaises(helper_client.HelperUnavailable) as caught:
                helper_client.require_helper()
        self.assertIn("appector-helper", str(caught.exception))

    def test_nonce_mismatching_events_are_dropped(self):
        """S-04: a spoofed event with a foreign nonce terminates the session."""
        # The fake process emits one event with a hardcoded wrong nonce before
        # run_helper has a chance to read a matching one.  Under S-04 the
        # client must raise HelperProtocolError immediately.
        import io as _io

        class _SpoofingProcess:
            def __init__(self):
                self.stdin = _io.StringIO()
                self.stdout = _io.StringIO(
                    json.dumps({
                        "type": "result",
                        "nonce": "f" * 32,  # deliberately wrong
                        "seq": 1,
                        "ok": True,
                        "message": "spoofed",
                    }) + "\n"
                )
                self.stderr = _io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

            def terminate(self):
                pass

        with patch.object(helper_client, "require_helper", return_value=Path("/x")):
            with patch("appector.helper_client.subprocess.Popen",
                       return_value=_SpoofingProcess()):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    with self.assertRaises(helper_client.HelperProtocolError) as ctx:
                        helper_client.run_helper("remove-snap", packages=["firefox"])
        self.assertIn("nonce", str(ctx.exception))

    def test_pkexec_argv_carries_env_for_older_runner(self):
        """S5 acceptance: the client passes the helper path through pkexec."""
        captured = {}

        def fake_popen(command, **kwargs):
            captured["command"] = command
            return _make_reflective_process("done", ok=True)

        with patch.object(helper_client, "require_helper",
                          return_value=Path("/usr/lib/appector/appector-helper")):
            with patch("appector.helper_client.subprocess.Popen",
                       side_effect=fake_popen):
                with patch("appector.helper_client.shutil.which",
                           return_value="/usr/bin/pkexec"):
                    result = helper_client.run_helper(
                        "remove-snap", packages=["firefox"]
                    )
        self.assertTrue(result.ok)
        self.assertEqual(
            captured["command"],
            ["/usr/bin/pkexec", "/usr/lib/appector/appector-helper", "remove-snap"],
        )


class Ux1PreAuthLockProbeTests(unittest.TestCase):
    """UX-1: advisory pre-auth lock probe + specific post-auth message."""

    @staticmethod
    def _fake_process(message, ok=False):
        return _make_reflective_process(message, ok=ok)

    def test_busy_lock_blocks_apt_action_before_any_spawn(self):
        with (
            patch.object(helper_client, "apt_lock_held", return_value=True),
            patch.object(helper_client, "require_helper") as require,
            patch("appector.helper_client.subprocess.Popen") as popen,
        ):
            result = helper_client.run_helper("remove-apt", packages=["vim"])
        self.assertFalse(result.ok)
        self.assertIn("Another package manager is running", result.message)
        self.assertIn("before asking for authorization", result.message)
        # No polkit prompt, no helper process: the failure is pre-auth.
        require.assert_not_called()
        popen.assert_not_called()

    def test_probe_is_never_consulted_for_non_apt_actions(self):
        with (
            patch.object(helper_client, "apt_lock_held", return_value=True) as probe,
            patch.object(
                helper_client,
                "require_helper",
                side_effect=helper_client.HelperUnavailable("boom"),
            ),
        ):
            with self.assertRaises(helper_client.HelperUnavailable):
                helper_client.run_helper("remove-snap", packages=["firefox"])
        probe.assert_not_called()

    def test_unknown_probe_result_still_runs_the_action(self):
        """None from the probe means "could not check" — never a block."""
        fake = self._fake_process("done", ok=True)
        with (
            patch.object(helper_client, "apt_lock_held", return_value=None),
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch(
                "appector.helper_client.shutil.which",
                return_value="/usr/bin/pkexec",
            ),
        ):
            result = helper_client.run_helper("remove-apt", packages=["vim"])
        self.assertTrue(result.ok)

    def test_post_auth_lock_failure_gets_the_specific_message(self):
        """A lock taken during the polkit prompt is reported, not raw."""
        raw = (
            "E: Could not get lock /var/lib/dpkg/lock-frontend. "
            "It is held by process 42 (unattended-upgr)."
        )
        fake = self._fake_process(raw, ok=False)
        with (
            patch.object(helper_client, "apt_lock_held", return_value=False),
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch(
                "appector.helper_client.shutil.which",
                return_value="/usr/bin/pkexec",
            ),
        ):
            result = helper_client.run_helper("remove-apt", packages=["vim"])
        self.assertFalse(result.ok)
        self.assertIn(
            "Another package-management operation is using APT/dpkg",
            result.message,
        )
        # The raw apt text is kept for diagnosis.
        self.assertIn("Could not get lock", result.message)

    def test_non_lock_failures_pass_through_unwrapped(self):
        fake = self._fake_process("E: Unable to locate package nope", ok=False)
        with (
            patch.object(helper_client, "apt_lock_held", return_value=False),
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch(
                "appector.helper_client.shutil.which",
                return_value="/usr/bin/pkexec",
            ),
        ):
            result = helper_client.run_helper("remove-apt", packages=["nope"])
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "E: Unable to locate package nope")


class HelperHardeningTests(unittest.TestCase):
    """S-06 (audit line), S-08 (stdin read cap), S-09 (deb source roots)."""

    def test_oversized_request_is_refused_before_json_parsing(self):
        import io as _io

        payload = "{" + " " * (helper.MAX_REQUEST_BYTES + 16)
        stdin, stdout = _io.StringIO(payload), _io.StringIO()
        with (
            patch("os.geteuid", return_value=0),
            patch("sys.stdin", stdin),
            patch("sys.stdout", stdout),
        ):
            code = helper.main(["remove-apt"])
        self.assertEqual(code, 1)
        self.assertIn(f"{helper.MAX_REQUEST_BYTES}-byte limit", stdout.getvalue())
        self.assertNotIn("invalid JSON", stdout.getvalue())

    def test_normal_sized_request_passes_the_read_cap(self):
        import io as _io

        payload = json.dumps({"version": 1, "nonce": "a" * 32})
        stdin = _io.StringIO(payload)
        captured = []
        with (
            patch("os.geteuid", return_value=0),
            patch("sys.stdin", stdin),
            patch(
                "appector.helper._write_event",
                side_effect=lambda _stream, event: captured.append(event),
            ),
        ):
            helper.main(["remove-apt"])
        # Parsing succeeded; the request then fails validation (no plan),
        # which still emits the mandatory result event.
        self.assertTrue(captured)
        self.assertEqual(captured[-1]["type"], "result")
        self.assertNotIn("byte limit", captured[-1].get("message", ""))

    def test_executed_handler_emits_one_audit_line(self):
        with (
            patch("appector.helper._emit_audit") as audit,
            patch("appector.helper.shutil.which", return_value=None),
        ):
            helper.process_request(_request(), stream=io.StringIO())
        audit.assert_called_once()
        message = audit.call_args.args[0]
        self.assertIn("action=remove-apt", message)
        self.assertIn("packages=demo-pkg", message)
        self.assertIn("uid=", message)
        self.assertIn("ok=0", message)

    def test_rejected_request_is_not_audited(self):
        with patch("appector.helper._emit_audit") as audit:
            helper.process_request(
                _request(action="nonexistent-action"), stream=io.StringIO()
            )
        audit.assert_not_called()

    def test_emit_audit_never_raises(self):
        # Best-effort by contract: journal trouble must not break the helper.
        helper._emit_audit("appector-helper action=test uid=0 ok=1 packages=-")

    def test_deb_source_outside_allowed_locations_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "demo.deb"
            source.write_bytes(b"reviewed-bytes")
            reviewed_hash = hashlib.sha256(b"reviewed-bytes").hexdigest()
            foreign_uid = source.stat().st_uid + 1

            with (
                patch("appector.helper.shutil.which",
                      return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch("appector.helper._deb_source_roots",
                      return_value=["/var/empty-appector"]),
                patch("appector.helper._invoking_uid", return_value=foreign_uid),
            ):
                result = helper.process_request(
                    {
                        "version": 1,
                        "action": "install-deb",
                        "nonce": _nonce(),
                        "files": [
                            {"path": str(source), "sha256": reviewed_hash}
                        ],
                    },
                    stream=io.StringIO(),
                )
            self.assertFalse(result["ok"])
            self.assertIn("allowed locations", result["message"])

    def test_deb_source_owned_by_the_invoking_user_is_allowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "demo.deb"
            source.write_bytes(b"reviewed-bytes")
            reviewed_hash = hashlib.sha256(b"reviewed-bytes").hexdigest()
            owner_uid = source.stat().st_uid

            run = SimpleNamespace(success=True, output="installed",
                                  returncode=0)
            with (
                patch("appector.helper.shutil.which",
                      return_value="/usr/bin/apt-get"),
                patch("appector.helper.HELPER_STAGING_ROOT",
                      Path(temporary) / "staging"),
                patch("appector.helper._deb_source_roots",
                      return_value=["/var/empty-appector"]),
                patch("appector.helper._invoking_uid", return_value=owner_uid),
                patch("appector.helper._run_streaming", return_value=run),
            ):
                result = helper.process_request(
                    {
                        "version": 1,
                        "action": "install-deb",
                        "nonce": _nonce(),
                        "files": [
                            {"path": str(source), "sha256": reviewed_hash}
                        ],
                    },
                    stream=io.StringIO(),
                )
            self.assertTrue(result["ok"])


class HelperBinaryVerificationTests(unittest.TestCase):
    """HELPER-1: require_helper() verifies ownership and mode of the binary."""

    def _stat_with(self, uid=0, mode=0o755):
        """Return a fake stat result with the given uid and mode."""
        import os as _os
        import stat as _stat
        from types import SimpleNamespace

        return SimpleNamespace(
            st_uid=uid,
            st_mode=_stat.S_IFREG | mode,
        )

    def test_root_owned_755_binary_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "appector-helper"
            binary.write_text("")
            os.chmod(binary, 0o755)
            # Patch ownership to root.
            fake_st = self._stat_with(uid=0, mode=0o755)
            with patch("pathlib.Path.stat", return_value=fake_st):
                # Should not raise.
                helper_client._verify_helper_binary(binary)

    def test_non_root_owned_binary_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "appector-helper"
            binary.write_text("")
            fake_st = self._stat_with(uid=1000, mode=0o755)
            with patch("pathlib.Path.stat", return_value=fake_st):
                with self.assertRaises(helper_client.HelperUnavailable) as ctx:
                    helper_client._verify_helper_binary(binary)
            self.assertIn("not owned by root", str(ctx.exception))

    def test_group_writable_binary_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "appector-helper"
            binary.write_text("")
            fake_st = self._stat_with(uid=0, mode=0o775)  # group-writable
            with patch("pathlib.Path.stat", return_value=fake_st):
                with self.assertRaises(helper_client.HelperUnavailable) as ctx:
                    helper_client._verify_helper_binary(binary)
            self.assertIn("group- or world-writable", str(ctx.exception))

    def test_world_writable_binary_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "appector-helper"
            binary.write_text("")
            fake_st = self._stat_with(uid=0, mode=0o757)  # world-writable
            with patch("pathlib.Path.stat", return_value=fake_st):
                with self.assertRaises(helper_client.HelperUnavailable) as ctx:
                    helper_client._verify_helper_binary(binary)
            self.assertIn("group- or world-writable", str(ctx.exception))

    def test_require_helper_skips_check_for_env_override(self):
        """APECTOR_HELPER paths are developer-owned; skip the root check."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "dev-helper"
            override.write_text("")
            os.chmod(override, 0o755)
            with (
                patch.dict(
                    os.environ,
                    {helper_client.HELPER_ENV_OVERRIDE: str(override)},
                ),
                patch("appector.helper_client.shutil.which",
                      return_value="/usr/bin/pkexec"),
                patch("os.geteuid", return_value=1000),
            ):
                # Should not raise even though the file is not root-owned.
                result = helper_client.require_helper()
            self.assertEqual(result, override)


class PolkitPolicyTests(unittest.TestCase):
    """S-09: the console helper needs no DISPLAY, so no allow_gui."""

    POLICY = (
        Path(__file__).resolve().parent.parent
        / "helper" / "com.appector.appector.policy"
    )

    def test_no_allow_gui_annotations_remain(self):
        text = self.POLICY.read_text(encoding="utf-8")
        self.assertNotIn("allow_gui", text)

    def test_every_action_is_bound_to_the_helper_path_and_argv1(self):
        text = self.POLICY.read_text(encoding="utf-8")
        self.assertEqual(text.count("policykit.exec.path"), 8)
        self.assertEqual(text.count("policykit.exec.argv1"), 8)
        self.assertEqual(text.count("<action id="), 8)


if __name__ == "__main__":
    unittest.main()


class Cancel1Tests(unittest.TestCase):
    """CANCEL-1: cancellation token reaches the helper process group."""

    def test_cancel_before_spawn_returns_cancelled_result(self):
        """Cancellation fired before the action is not a protocol error."""
        import threading

        cancel = threading.Event()
        cancel.set()
        # remove-snap bypasses the apt_lock_held probe entirely, so the
        # cancel watcher catches it.
        fake = _make_reflective_process("done", ok=True)
        with (
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen", return_value=fake),
            patch("appector.helper_client.shutil.which",
                  return_value="/usr/bin/pkexec"),
        ):
            result = helper_client.run_helper(
                "remove-snap", packages=["firefox"], cancel=cancel
            )
        self.assertFalse(result.ok)
        self.assertIn("cancelled", result.message.lower())

    def test_cancel_kills_long_running_helper(self):
        """Watcher kills the helper's process group when cancel fires mid-run."""
        import threading
        import io as _io

        killed = threading.Event()
        cancel = threading.Event()

        class _StuckProcess:
            """Never writes anything; simulates a stalled helper."""

            def __init__(self):
                self.stdin = _io.StringIO()
                self._killed = killed
                self.stderr = _io.StringIO("")
                self.returncode = -15
                self.pid = 99999  # fake; os.getpgid will fail gracefully

            @property
            def stdout(self):
                return self

            def __iter__(self):
                self._killed.wait(timeout=10)
                return iter([])

            def read(self):
                self._killed.wait(timeout=10)
                return ""

            def close(self):
                pass

            def wait(self, timeout=None):
                self._killed.wait(timeout=timeout or 5)
                return -15

            def kill(self):
                self._killed.set()

            def terminate(self):
                self._killed.set()

        def fire_cancel():
            import time
            time.sleep(0.3)
            cancel.set()

        with (
            patch.object(helper_client, "require_helper", return_value=Path("/x")),
            patch("appector.helper_client.subprocess.Popen",
                  return_value=_StuckProcess()),
            patch("appector.helper_client.shutil.which",
                  return_value="/usr/bin/pkexec"),
        ):
            t = threading.Thread(target=fire_cancel, daemon=True)
            t.start()
            result = helper_client.run_helper(
                "remove-snap", packages=["firefox"], cancel=cancel
            )

        self.assertFalse(result.ok)
        self.assertIn("cancelled", result.message.lower())
        self.assertTrue(killed.is_set())

    def test_batch_removal_cancel_token_stops_between_items(self):
        """Cancelling mid-batch marks remaining items as not-started."""
        from types import SimpleNamespace

        from appector import actions
        from appector.ui.tasks import CancelToken

        call_count = [0]
        token = CancelToken()

        def fake_execute_removal(app):
            call_count[0] += 1
            if call_count[0] >= 1:
                token.cancel()
            return True, "Removed."

        apps = [
            SimpleNamespace(
                name=f"App{i}", manager="Manual",
                package_id=f"app{i}", installation=""
            )
            for i in range(5)
        ]
        with patch("appector.actions.execute_removal",
                   side_effect=fake_execute_removal):
            results, summary = actions.execute_batch_removal(
                apps, cancel_token=token
            )

        success_count = sum(1 for _, ok, _ in results if ok)
        not_started = sum(
            1 for _, _, msg in results if msg == "Not started (cancelled)."
        )
        self.assertGreaterEqual(success_count, 1)
        self.assertGreaterEqual(not_started, 1)
        self.assertIn("not started", summary)


class Meta1HelperGateTests(unittest.TestCase):
    """META-1: root-side metadata gate in handle_remove_apt."""

    def _request(self, packages=("demo-pkg",)):
        plan_obj = _plan(action="remove", package_ids=packages, removed=packages)
        return {
            "version": 1,
            "action": "remove-apt",
            "nonce": _nonce(),
            "packages": list(packages),
            "plan_hash": plan_obj.plan_hash,
            "plan": {
                "action": "remove",
                "package_ids": list(packages),
                "removed_preview": list(packages),
                "text": "",
                "plan_hash": plan_obj.plan_hash,
            },
        }

    def test_essential_package_blocked_by_metadata_gate(self):
        """An Essential:yes package is refused even if it passes name checks."""
        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["demo-pkg"])),
            patch("appector.helper.get_apt_metadata_map",
                  return_value={"demo-pkg": {"essential": "yes",
                                              "priority": "optional",
                                              "section": "misc"}}),
        ):
            result = helper.process_request(
                self._request(packages=("demo-pkg",)),
                stream=io.StringIO(),
            )
        self.assertFalse(result["ok"])
        self.assertIn("dpkg metadata check", result["message"])
        self.assertIn("demo-pkg", result["message"])

    def test_required_priority_package_blocked(self):
        """Priority:required is treated as critical root-side."""
        # Use a name not in the static denylist to prove the metadata gate
        # is what blocks it, not the name heuristics.
        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["my-lib"])),
            patch("appector.helper.get_apt_metadata_map",
                  return_value={"my-lib": {"essential": "no",
                                            "priority": "required",
                                            "section": "libs"}}),
        ):
            result = helper.process_request(
                self._request(packages=("my-lib",)),
                stream=io.StringIO(),
            )
        self.assertFalse(result["ok"])
        self.assertIn("dpkg metadata check", result["message"])

    def test_normal_priority_package_passes_metadata_gate(self):
        """An optional-priority package is not blocked by the metadata gate."""
        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["vim"])),
            patch("appector.helper.get_apt_metadata_map",
                  return_value={"vim": {"essential": "no",
                                        "priority": "optional",
                                        "section": "editors"}}),
            patch("appector.helper._run_streaming",
                  return_value=SimpleNamespace(success=True, output="ok",
                                               returncode=0)),
        ):
            result = helper.process_request(
                self._request(packages=("vim",)),
                stream=io.StringIO(),
            )
        self.assertTrue(result["ok"])

    def test_metadata_query_failure_blocks_package(self):
        """Unclassifiable packages fail closed."""
        with (
            patch("appector.helper.shutil.which",
                  return_value="/usr/bin/apt-get"),
            patch("appector.helper._simulate_apt",
                  return_value=(0, "", ["obscure-pkg"])),
            # Empty map = dpkg-query returned no data for the package.
            patch("appector.helper.get_apt_metadata_map", return_value={}),
            patch("appector.helper._run_streaming",
                  return_value=SimpleNamespace(success=True, output="ok",
                                               returncode=0)),
        ):
            result = helper.process_request(
                self._request(packages=("obscure-pkg",)),
                stream=io.StringIO(),
            )
        self.assertFalse(result["ok"])
