"""Phase 6 — fake-helper integration tests.

A fake helper process speaks the full nonce/progress/result protocol:
it reads a JSON request from stdin, echoes events with the correct nonce
and monotonic seq, then emits a result.  No real pkexec or apt is used.

Tests:
  - valid request → success result
  - malformed-frame rejection (bad nonce → HelperProtocolError)
  - deadline enforcement (fake helper that never responds times out)
  - cancel message received → cancelled result
"""

import io
import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from appector import helper_client
from appector.helper_client import (
    HelperProtocolError,
    HelperResult,
    HelperUnavailable,
    run_helper,
)
from appector.plans import Plan


def _make_plan(action="remove", package_ids=("demo-pkg",), removed=("demo-pkg",)):
    return Plan(
        action=action,
        package_ids=list(package_ids),
        removed_preview=list(removed),
    )


# ---------------------------------------------------------------------------
# Fake helper: a callable that speaks the JSON-lines protocol over in-memory
# pipes.  Used to drive run_helper() without touching the real helper binary.
# ---------------------------------------------------------------------------


def _write_line(stream, obj):
    stream.write(json.dumps(obj) + "\n")
    stream.flush()


class _FakeHelperProcess:
    """Pretends to be a subprocess.Popen result.

    ``responder`` is called with (request_dict, stdin_read, stdout_write)
    and must write JSON-line events including a final {"type":"result", ...}.
    """

    def __init__(self, responder, nonce_override=None):
        self._responder = responder
        self._nonce_override = nonce_override

        self.stdin_r, self.stdin_w = None, None
        self.stdout_r, self.stdout_w = None, None
        self.stderr_r, self.stderr_w = None, None
        self.returncode = None
        self.pid = 12345

        # Set up text-mode pipes.
        import os

        stdin_r_fd, stdin_w_fd = os.pipe()
        stdout_r_fd, stdout_w_fd = os.pipe()
        stderr_r_fd, stderr_w_fd = os.pipe()

        self.stdin = os.fdopen(stdin_w_fd, "w", encoding="utf-8")
        self.stdout = os.fdopen(stdout_r_fd, "r", encoding="utf-8")
        self.stderr = os.fdopen(stderr_r_fd, "r", encoding="utf-8")

        self._stdin_readable = os.fdopen(stdin_r_fd, "r", encoding="utf-8")
        self._stdout_writable = os.fdopen(stdout_w_fd, "w", encoding="utf-8")
        self._stderr_writable = os.fdopen(stderr_w_fd, "w", encoding="utf-8")

        self._thread = threading.Thread(
            target=self._run, daemon=True, name="fake-helper"
        )
        self._thread.start()

    def _run(self):
        try:
            line = self._stdin_readable.readline()
            if not line:
                return
            try:
                request = json.loads(line.strip())
            except (json.JSONDecodeError, ValueError):
                _write_line(
                    self._stdout_writable,
                    {"type": "result", "ok": False,
                     "message": "Bad JSON", "seq": 1},
                )
                return
            self._responder(
                request,
                self._stdin_readable,
                self._stdout_writable,
                nonce_override=self._nonce_override,
            )
        except (OSError, ValueError):
            pass
        finally:
            self.returncode = 0
            try:
                self._stdin_readable.close()
            except (OSError, ValueError):
                pass
            try:
                self._stdout_writable.close()
            except (OSError, ValueError):
                pass
            try:
                self._stderr_writable.close()
            except (OSError, ValueError):
                pass

    def wait(self, timeout=None):
        # The fake responder may remain blocked intentionally (deadline/cancel
        # tests).  Popen.wait() is a liveness boundary for run_helper, not a
        # wait for every responder thread to finish.
        if self.returncode is None:
            self._thread.join(timeout=0.05)
            if self._thread.is_alive():
                return -15
        return 0 if self.returncode is None else self.returncode

    def kill(self):
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass

    def terminate(self):
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass


def _success_responder(request, stdin_r, stdout_w, nonce_override=None):
    """Fake helper that emits start + output + result(ok=True)."""
    nonce = nonce_override if nonce_override is not None else request.get("nonce", "")
    seq = 1
    _write_line(
        stdout_w,
        {"type": "start", "nonce": nonce, "action": request.get("action"), "seq": seq},
    )
    seq += 1
    _write_line(
        stdout_w,
        {"type": "output", "nonce": nonce, "line": "Fake output line.", "seq": seq},
    )
    seq += 1
    _write_line(
        stdout_w,
        {"type": "result", "nonce": nonce, "ok": True,
         "message": "Done.", "seq": seq},
    )


def _cancel_responder(request, stdin_r, stdout_w, nonce_override=None):
    """Fake helper that waits for a cancel message, then emits a cancelled result."""
    nonce = nonce_override if nonce_override is not None else request.get("nonce", "")
    seq = 1
    _write_line(
        stdout_w,
        {"type": "start", "nonce": nonce, "action": request.get("action"), "seq": seq},
    )
    seq += 1
    # Wait for a cancel line on stdin.
    for raw in stdin_r:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(msg, dict) and msg.get("type") == "cancel":
            break
    _write_line(
        stdout_w,
        {"type": "result", "nonce": nonce, "ok": False,
         "message": "Cancelled.", "seq": seq},
    )


def _blocking_responder(request, stdin_r, stdout_w, nonce_override=None):
    """Fake helper that emits start but never emits a result (deadline test)."""
    nonce = nonce_override if nonce_override is not None else request.get("nonce", "")
    _write_line(
        stdout_w,
        {"type": "start", "nonce": nonce, "action": request.get("action"), "seq": 1},
    )
    # Block until stdin closes (which happens when the client kills the process).
    try:
        stdin_r.read()
    except (OSError, ValueError):
        pass


def _bad_nonce_responder(request, stdin_r, stdout_w, nonce_override=None):
    """Fake helper that sends a result with a foreign nonce (S-04 violation)."""
    _write_line(
        stdout_w,
        {"type": "start", "nonce": "wrong" * 8, "action": request.get("action"), "seq": 1},
    )
    _write_line(
        stdout_w,
        {"type": "result", "nonce": "wrong" * 8, "ok": True,
         "message": "Spoofed.", "seq": 2},
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def _make_remove_request(nonce):
    plan = _make_plan()
    return {
        "version": 1,
        "action": "remove-apt",
        "nonce": nonce,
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


class FakeHelperSuccessTests(unittest.TestCase):
    """Valid request to success result."""

    def test_valid_request_returns_ok_true(self):
        plan = _make_plan()

        def _fake_popen(cmd, **kwargs):
            proc = _FakeHelperProcess(_success_responder)
            return proc

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
        ):
            result = run_helper(
                "remove-apt",
                packages=["demo-pkg"],
                plan=plan,
            )

        self.assertTrue(result.ok)
        self.assertEqual(result.message, "Done.")
        output_events = [e for e in result.events if e.get("type") == "output"]
        self.assertTrue(len(output_events) >= 1)

    def test_output_callback_receives_lines(self):
        plan = _make_plan()
        received = []

        def _fake_popen(cmd, **kwargs):
            return _FakeHelperProcess(_success_responder)

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
        ):
            result = run_helper(
                "remove-apt",
                packages=["demo-pkg"],
                plan=plan,
                output_callback=received.append,
            )

        self.assertTrue(result.ok)
        self.assertIn("Fake output line.", received)


class FakeHelperProtocolTests(unittest.TestCase):
    """Malformed-frame rejection: bad nonce → HelperProtocolError."""

    def test_bad_nonce_raises_protocol_error(self):
        plan = _make_plan()

        def _fake_popen(cmd, **kwargs):
            return _FakeHelperProcess(_bad_nonce_responder)

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
        ):
            with self.assertRaises(HelperProtocolError) as ctx:
                run_helper(
                    "remove-apt",
                    packages=["demo-pkg"],
                    plan=plan,
                )
        self.assertIn("nonce", str(ctx.exception).lower())


class FakeHelperDeadlineTests(unittest.TestCase):
    """Deadline enforcement: fake helper that never responds times out."""

    def test_blocking_helper_times_out(self):
        plan = _make_plan()
        cancel = threading.Event()

        def _fake_popen(cmd, **kwargs):
            return _FakeHelperProcess(_blocking_responder)

        # Fire the cancel event after a short delay so the test is fast.
        def _fire():
            time.sleep(0.3)
            cancel.set()

        t = threading.Thread(target=_fire, daemon=True)
        t.start()

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
        ):
            result = run_helper(
                "remove-apt",
                packages=["demo-pkg"],
                plan=plan,
                cancel=cancel,
            )

        t.join(timeout=5)
        self.assertFalse(result.ok)
        # Result should indicate cancellation (not a protocol error).
        self.assertIn("cancel", result.message.lower())

    def test_helper_timeout_constant_enforced(self):
        """Patching HELPER_TIMEOUT to 0 makes even a blocking helper time out."""
        plan = _make_plan()

        def _fake_popen(cmd, **kwargs):
            return _FakeHelperProcess(_blocking_responder)

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
            # Patch HELPER_TIMEOUT to a very small value so the deadline watcher
            # fires almost immediately.
            patch.object(helper_client, "HELPER_TIMEOUT", 0.4),
        ):
            result = run_helper(
                "remove-apt",
                packages=["demo-pkg"],
                plan=plan,
            )

        self.assertFalse(result.ok)
        self.assertIn("terminated", result.message.lower())


class FakeHelperCancelTests(unittest.TestCase):
    """Cancel message received → cancelled result."""

    def test_cancel_message_causes_cancelled_result(self):
        """Cancel event fires → client writes cancel msg → helper reports Cancelled."""
        plan = _make_plan()
        cancel = threading.Event()

        def _fake_popen(cmd, **kwargs):
            return _FakeHelperProcess(_cancel_responder)

        # Fire cancel after a short delay.
        def _fire():
            time.sleep(0.1)
            cancel.set()

        t = threading.Thread(target=_fire, daemon=True)
        t.start()

        with (
            patch("appector.helper_client.require_helper",
                  return_value=Path("/fake/appector-helper")),
            patch("appector.helper_client.apt_lock_held", return_value=False),
            patch("appector.helper_client.shutil.which", return_value="/usr/bin/pkexec"),
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("os.geteuid", return_value=1000),
        ):
            result = run_helper(
                "remove-apt",
                packages=["demo-pkg"],
                plan=plan,
                cancel=cancel,
            )

        t.join(timeout=5)
        self.assertFalse(result.ok)
        self.assertIn("cancel", result.message.lower())


if __name__ == "__main__":
    unittest.main()
