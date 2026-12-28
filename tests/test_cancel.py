"""CANCEL-1: interrupting a privileged or running action.

The GUI parts cannot run here (no GTK, no pkexec), so these tests cover the
three pieces the UI relies on: the APT-specific process stop, the helper's
cancel message, and the client's cancel channel with its backstop.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from appector import _proc, helper, helper_client

RUNTIME = sys.executable
FAKE_HELPER = Path(__file__).with_name("fake_helper.py")


def _write_script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


class AptCancelTests(unittest.TestCase):
    """Decision 2026-12-06: SIGTERM apt itself, so dpkg finishes its package."""

    def test_cancel_lets_the_running_dpkg_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_marker = root / "child.done"
            term_marker = root / "apt.term"
            script = _write_script(
                root,
                "fake_apt.py",
                f"""
                import pathlib, signal, subprocess, sys, threading, time

                child = subprocess.Popen([
                    sys.executable,
                    "-c",
                    "import pathlib,sys,time; time.sleep(1.2); "
                    "pathlib.Path(sys.argv[1]).write_text('child')",
                    {str(child_marker)!r},
                ])
                stopped = threading.Event()
                signal.signal(signal.SIGTERM, lambda *_: stopped.set())
                print("ready", flush=True)
                while not stopped.is_set():
                    time.sleep(0.05)
                child.wait()
                pathlib.Path({str(term_marker)!r}).write_text("term")
                """,
            )

            cancel = threading.Event()

            def on_line(line):
                if "ready" in line:
                    cancel.set()

            result = _proc.run(
                [RUNTIME, str(script)],
                cancel=cancel,
                uses_apt=True,
                stream_cb=on_line,
                timeout=30,
            )

            self.assertTrue(result.cancelled)
            self.assertEqual(result.returncode, 130)
            self.assertIn("dpkg --configure -a", result.output)
            # The child is the stand-in for dpkg: it must not be killed.
            self.assertTrue(child_marker.exists(), "the child process was killed")
            self.assertTrue(term_marker.exists(), "apt did not get the graceful signal")

    def test_dpkg_descendant_is_detected_by_name(self):
        code = (
            "import ctypes, time; "
            "ctypes.CDLL(None).prctl(15, b'dpkg', 0, 0, 0); "
            "print('ready', flush=True); time.sleep(20)"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            deadline = time.monotonic() + 5
            seen = False
            while time.monotonic() < deadline:
                if _proc._has_dpkg_descendant(os.getpid()):
                    seen = True
                    break
                time.sleep(0.05)
            self.assertTrue(seen, "the renamed dpkg child was not detected")
        finally:
            process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()
        self.assertFalse(_proc._has_dpkg_descendant(os.getpid()))

    def test_slow_package_extends_the_grace_instead_of_being_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_marker = root / "dpkg.done"
            script = _write_script(
                root,
                "slow_package_apt.py",
                f"""
                import pathlib, signal, subprocess, sys, threading, time

                child = subprocess.Popen([
                    sys.executable,
                    "-c",
                    "import ctypes, pathlib, sys, time; "
                    "ctypes.CDLL(None).prctl(15, b'dpkg', 0, 0, 0); "
                    "time.sleep(2.0); "
                    "pathlib.Path(sys.argv[1]).write_text('done')",
                    {str(child_marker)!r},
                ])
                stopped = threading.Event()
                signal.signal(signal.SIGTERM, lambda *_: stopped.set())
                print("ready", flush=True)
                while not stopped.is_set():
                    time.sleep(0.05)
                child.wait()
                """,
            )

            cancel = threading.Event()

            def on_line(line):
                if "ready" in line:
                    cancel.set()

            with patch.object(_proc, "APT_CANCEL_GRACE_SECONDS", 0.5):
                result = _proc.run(
                    [RUNTIME, str(script)],
                    cancel=cancel,
                    uses_apt=True,
                    stream_cb=on_line,
                    timeout=30,
                )

            self.assertTrue(result.cancelled)
            time.sleep(0.2)
            self.assertTrue(
                child_marker.exists(),
                "dpkg was killed mid-package after the grace expired",
            )

    def test_apt_that_ignores_sigterm_is_stopped_as_a_last_resort(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_marker = root / "child.done"
            script = _write_script(
                root,
                "stuck_apt.py",
                f"""
                import pathlib, signal, subprocess, sys, time

                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                subprocess.Popen([
                    sys.executable,
                    "-c",
                    "import pathlib,sys,time; time.sleep(30); "
                    "pathlib.Path(sys.argv[1]).write_text('child')",
                    {str(child_marker)!r},
                ])
                print("ready", flush=True)
                time.sleep(30)
                """,
            )

            cancel = threading.Event()
            started = time.monotonic()

            def on_line(line):
                if "ready" in line:
                    cancel.set()

            with patch.object(_proc, "APT_CANCEL_GRACE_SECONDS", 0.5):
                result = _proc.run(
                    [RUNTIME, str(script)],
                    cancel=cancel,
                    uses_apt=True,
                    stream_cb=on_line,
                    timeout=30,
                )

            elapsed = time.monotonic() - started
            self.assertTrue(result.cancelled)
            self.assertLess(elapsed, 10, "the grace period was not applied")
            time.sleep(0.2)
            self.assertFalse(
                child_marker.exists(), "the process group was not stopped"
            )


class HelperCancelProtocolTests(unittest.TestCase):
    def test_stdin_watcher_sets_the_cancel_event(self):
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "rb")
        writer = os.fdopen(write_fd, "wb")
        try:
            with patch.object(helper.sys, "stdin", _Stdin(reader)):
                cancel = helper._watch_stdin_for_cancel()
                writer.write(b'{"cancel": true}\n')
                writer.flush()
                self.assertTrue(cancel.wait(5))
        finally:
            writer.close()
            reader.close()

    def test_malformed_cancel_lines_are_ignored(self):
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "rb")
        writer = os.fdopen(write_fd, "wb")
        try:
            with patch.object(helper.sys, "stdin", _Stdin(reader)):
                cancel = helper._watch_stdin_for_cancel()
                writer.write(b"not json\n")
                writer.flush()
                self.assertFalse(cancel.wait(0.3))
                writer.write(b'{"cancel": true}\n')
                writer.flush()
                self.assertTrue(cancel.wait(5))
        finally:
            writer.close()
            reader.close()

    def test_cancel_before_the_handler_runs_skips_it(self):
        called = []

        def fake_handler(request, stream):
            called.append(True)
            return {"ok": True, "message": "should not run"}

        request = {
            "version": 1,
            "action": "remove-snap",
            "nonce": "a" * 32,
            "packages": ["browser"],
        }
        stream = io.StringIO()
        cancel = threading.Event()
        cancel.set()
        with patch.dict(helper.HANDLERS, {"remove-snap": fake_handler}):
            helper.process_request(
                request,
                stream=stream,
                authorized_action="remove-snap",
                cancel=cancel,
            )

        self.assertEqual(called, [])
        result = json.loads(stream.getvalue().splitlines()[-1])
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["ok"])
        self.assertIn("before the action started", result["message"])

    def test_a_cancelled_handler_result_is_marked_cancelled(self):
        def fake_handler(request, stream):
            stream.cancelled = True
            return {"ok": True, "message": "", "returncode": 0}

        request = {
            "version": 1,
            "action": "remove-snap",
            "nonce": "a" * 32,
            "packages": ["browser"],
        }
        stream = io.StringIO()
        with patch.dict(helper.HANDLERS, {"remove-snap": fake_handler}):
            helper.process_request(
                request,
                stream=stream,
                authorized_action="remove-snap",
                cancel=threading.Event(),
            )

        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        result = events[-1]
        self.assertEqual(result["type"], "result")
        self.assertFalse(result["ok"])
        self.assertTrue(result["cancelled"])


class HelperClientCancelTests(unittest.TestCase):
    def _run(self, mode, **kwargs):
        with (
            patch.dict(
                os.environ,
                {
                    "APECTOR_HELPER": str(FAKE_HELPER),
                    "FAKE_HELPER_MODE": mode,
                },
            ),
            patch.object(helper_client.os, "geteuid", return_value=0),
        ):
            return helper_client.run_helper("apt-update", **kwargs)

    def test_cancel_request_is_written_and_the_result_is_cancelled(self):
        cancel = threading.Event()
        result = self._run(
            "cancel",
            cancel=cancel,
            output_callback=lambda line: cancel.set(),
        )
        self.assertTrue(result.cancelled)
        self.assertFalse(result.ok)
        self.assertEqual(result.returncode, 130)
        self.assertIn("cancelled", result.message.lower())

    def test_older_helper_is_unblocked_by_the_handshake(self):
        with patch.object(helper_client, "CANCEL_HANDSHAKE_SECONDS", 0.5):
            result = self._run("old", cancel=threading.Event())
        self.assertTrue(result.ok)
        self.assertFalse(result.cancelled)


class OperationCancelTests(unittest.TestCase):
    """The token reaches the operation layer and partial results are reported."""

    def test_helper_wrappers_forward_the_cancel_token(self):
        cancel = threading.Event()
        with patch.object(
            helper_client,
            "run_helper",
            return_value=helper_client.HelperResult(ok=True, message="ok"),
        ) as run:
            helper_client.remove_snap(["browser"], cancel=cancel)
            helper_client.remove_flatpak_system(
                ["org.example.App"], installation="system", cancel=cancel
            )
            helper_client.remove_apt(["vim"], plan=None, cancel=cancel)
            helper_client.apt_upgrade(["vim"], plan=None, cancel=cancel)
            helper_client.apt_autoremove(None, cancel=cancel)
            helper_client.flatpak_update_system(["org.example.App"], cancel=cancel)

        for call in run.call_args_list:
            self.assertIs(call.kwargs["cancel"], cancel)

    def test_pre_cancelled_batch_marks_every_item_cancelled(self):
        apps = [
            types.SimpleNamespace(
                manager="AppImage",
                name=f"App {index}",
                package_id=f"app-{index}",
                installation="",
                details="",
                removal_paths=[],
            )
            for index in range(2)
        ]
        cancel = threading.Event()
        cancel.set()

        from appector import actions

        with patch.object(actions, "execute_removal") as remove:
            results, summary = actions.execute_batch_removal(
                apps, cancel=cancel
            )

        remove.assert_not_called()
        self.assertEqual(len(results), 2)
        self.assertTrue(all(not success for _, success, _ in results))
        self.assertTrue(
            all(
                message.startswith(actions.NOT_STARTED_MESSAGE)
                for _, _, message in results
            )
        )
        self.assertEqual(
            summary, "0 removed, 0 failed, 0 cancelled, 2 not started."
        )

    def test_cancelled_privileged_update_is_reported_and_stops_later_groups(self):
        from appector import actions

        cancel = threading.Event()
        cancel.set()
        updates = [
            {"manager": "APT", "scope": None, "id": "vim"},
            {"manager": "Snap", "scope": None, "id": "browser"},
        ]
        with (
            patch.object(actions, "prepare_available_updates", return_value=({}, [])),
            patch.object(actions.helper_client, "apt_upgrade") as upgrade,
            patch.object(actions.helper_client, "run_helper") as run,
        ):
            success, summary = actions.execute_available_updates(
                updates, cancel=cancel
            )

        upgrade.assert_not_called()
        run.assert_not_called()
        self.assertFalse(success)
        self.assertIn("cancelled before this group ran", summary)

    def test_active_update_groups_receive_the_cancel_token(self):
        """P1-B: the token reaches the group that is already running.

        Before the fix only the Snap group was cancelled mid-flight; APT,
        system Flatpak and user Flatpak ignored the token, so Cancel could
        stop later groups while the active one kept running.
        """
        from appector import actions

        cancel = threading.Event()
        updates = [
            {"manager": "APT", "scope": None, "id": "vim"},
            {"manager": "Flatpak", "scope": "user", "id": "org.example.User"},
            {"manager": "Flatpak", "scope": "system", "id": "org.example.App"},
            {"manager": "Snap", "scope": None, "id": "browser"},
        ]
        helper_ok = helper_client.HelperResult(ok=True, message="ok")
        with (
            patch.object(
                actions, "prepare_available_updates", return_value=({}, [])
            ),
            patch.object(
                actions,
                "_run_command_raw",
                return_value=(
                    0,
                    "0 upgraded, 0 newly installed, 0 to remove\n",
                ),
            ),
            patch.object(actions.shutil, "which", return_value="/usr/bin/tool"),
            patch.object(
                actions.helper_client, "apt_upgrade", return_value=helper_ok
            ) as upgrade,
            patch.object(
                actions.helper_client,
                "flatpak_update_system",
                return_value=helper_ok,
            ) as system_update,
            patch.object(
                actions.helper_client, "snap_update", return_value=helper_ok
            ) as snap_update,
            patch.object(
                actions, "_run_command_stream", return_value=(True, "")
            ) as stream,
        ):
            _success, summary = actions.execute_available_updates(
                updates, cancel=cancel
            )

        self.assertIs(upgrade.call_args.kwargs["cancel"], cancel)
        self.assertIs(system_update.call_args.kwargs["cancel"], cancel)
        self.assertIs(snap_update.call_args.kwargs["cancel"], cancel)
        self.assertIs(stream.call_args.kwargs["cancel"], cancel)
        self.assertNotIn("cancelled", summary)


class CancellationReviewTests(unittest.TestCase):
    """Defects found by the fresh-eyes review of the cancellation change."""

    def test_autoremove_forwards_cancel_and_reports_cancellation(self):
        from appector import actions
        from appector.plans import Plan

        cancel = threading.Event()
        result = helper_client.HelperResult(
            ok=False, message="Command was cancelled.", cancelled=True
        )
        with (
            patch.object(
                actions, "_run_command_raw", return_value=(0, "Remv vim")
            ),
            patch.object(
                actions, "check_apt_removal_plan", return_value=(True, "")
            ),
            patch.object(
                actions.helper_client, "apt_autoremove", return_value=result
            ) as run,
        ):
            success, message = actions.execute_apt_autoremove(
                plan=Plan(action="autoremove"), cancel=cancel
            )

        self.assertFalse(success)
        self.assertEqual(message, "Command was cancelled.")
        self.assertIs(run.call_args.kwargs["cancel"], cancel)

    def test_single_flatpak_removal_rejects_an_unsafe_package_id(self):
        from appector import actions

        app = types.SimpleNamespace(
            name="Example",
            manager="Flatpak",
            package_id="--user org.example.App",
            installation="user",
            details="",
        )
        with (
            patch.object(actions, "is_blocked", return_value=False),
            patch.object(actions, "can_remove", return_value=True),
            patch.object(actions, "_run_command_raw") as run,
            patch.object(actions.helper_client, "remove_flatpak_system") as helper,
        ):
            success, message = actions.execute_removal(app)

        run.assert_not_called()
        helper.assert_not_called()
        self.assertFalse(success)
        self.assertIn("Unsafe or invalid Flatpak package ID", message)

    def test_user_flatpak_removal_is_cancellable(self):
        from appector import actions

        app = types.SimpleNamespace(
            name="Example",
            manager="Flatpak",
            package_id="org.example.App",
            installation="user",
            details="",
        )
        cancel = threading.Event()
        with (
            patch.object(actions, "is_blocked", return_value=False),
            patch.object(actions, "can_remove", return_value=True),
            patch.object(actions.shutil, "which", return_value="/usr/bin/flatpak"),
            patch.object(
                actions,
                "_run_command_raw",
                return_value=(130, "Command was cancelled."),
            ) as run,
        ):
            success, message = actions.execute_removal(app, cancel=cancel)

        self.assertFalse(success)
        self.assertEqual(message, "Cancelled.")
        self.assertIs(run.call_args.kwargs["cancel"], cancel)

    def test_system_flatpak_removal_forwards_cancel_to_the_helper(self):
        from appector import actions

        app = types.SimpleNamespace(
            name="Example",
            manager="Flatpak",
            package_id="org.example.App",
            installation="system",
            details="",
        )
        cancel = threading.Event()
        result = helper_client.HelperResult(
            ok=False, message="Command was cancelled.", cancelled=True
        )
        with (
            patch.object(actions, "is_blocked", return_value=False),
            patch.object(actions, "can_remove", return_value=True),
            patch.object(
                actions.helper_client, "remove_flatpak_system", return_value=result
            ) as remove,
        ):
            success, message = actions.execute_removal(app, cancel=cancel)

        self.assertFalse(success)
        self.assertEqual(message, "Command was cancelled.")
        self.assertIs(remove.call_args.kwargs["cancel"], cancel)

    def test_cancelled_manual_removal_deletes_nothing(self):
        from appector import actions

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "tool"
            target.write_text("binary", encoding="utf-8")
            app = types.SimpleNamespace(
                name="Tool",
                manager="Manual",
                package_id=str(target),
                installation="",
                details="",
                removal_paths=[str(target)],
            )
            cancel = threading.Event()
            cancel.set()
            with (
                patch.object(actions, "is_blocked", return_value=False),
                patch.object(actions, "can_remove", return_value=True),
                patch.object(
                    actions,
                    "_manual_removal_paths",
                    return_value=[str(target)],
                ),
                patch.object(
                    actions,
                    "_validate_removal_file",
                    return_value=str(target),
                ),
            ):
                success, message = actions.execute_removal(app, cancel=cancel)

            self.assertFalse(success)
            self.assertEqual(message, "Cancelled.")
            self.assertTrue(target.exists(), "a cancelled removal deleted a file")

    def test_single_item_apt_removal_forwards_cancel(self):
        from appector import actions
        from appector.plans import Plan

        cancel = threading.Event()
        app = types.SimpleNamespace(
            name="Vim",
            manager="APT",
            package_id="vim",
            installation="",
            details="",
        )
        result = helper_client.HelperResult(
            ok=False, message="Command was cancelled.", cancelled=True
        )
        with (
            patch.object(actions, "can_remove_single", return_value=True),
            patch.object(
                actions, "simulate_apt_remove_multiple",
                return_value=(True, "", []),
            ),
            patch.object(
                actions, "check_apt_removal_plan", return_value=(True, "")
            ),
            patch.object(actions, "running_package_manager", return_value=None),
            patch.object(
                actions.helper_client, "remove_apt", return_value=result
            ) as run,
        ):
            success, message = actions.execute_apt_removal(
                app, plan=Plan(action="remove"), cancel=cancel
            )

        self.assertFalse(success)
        self.assertEqual(message, "Command was cancelled.")
        self.assertIs(run.call_args.kwargs["cancel"], cancel)

    def test_cancel_mid_group_leaves_later_groups_not_started(self):
        from appector import actions

        cancel = threading.Event()
        snap_app = types.SimpleNamespace(
            name="Snap App",
            manager="Snap",
            package_id="browser",
            installation="",
            details="",
        )
        flatpak_app = types.SimpleNamespace(
            name="Flatpak App",
            manager="Flatpak",
            package_id="org.example.App",
            installation="system",
            details="system",
        )

        def remove_snap(package_ids, **kwargs):
            cancel.set()
            return helper_client.HelperResult(
                ok=False, message="Command was cancelled.", cancelled=True
            )

        with (
            patch.object(actions.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(actions.helper_client, "remove_snap", side_effect=remove_snap),
            patch.object(actions.helper_client, "remove_flatpak_system") as flatpak_remove,
        ):
            results, summary = actions.execute_batch_removal(
                [snap_app, flatpak_app], cancel=cancel
            )

        flatpak_remove.assert_not_called()
        self.assertIn("1 cancelled", summary)
        self.assertIn("1 not started", summary)
        self.assertFalse(
            any(message == "No removal result." for _, _, message in results)
        )


class _Stdin:
    """Minimal sys.stdin stand-in exposing the byte buffer the watcher uses."""

    def __init__(self, buffer):
        self.buffer = buffer


if __name__ == "__main__":
    unittest.main()
