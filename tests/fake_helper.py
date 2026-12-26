#!/usr/bin/env python3
"""Stand-in for the installed Appector helper (TEST-1).

The real helper needs root and polkit; this script speaks the same JSON
protocol over stdin/stdout so the client's framing rules (S-04 nonce and
sequence, S-06 result terminal) can be exercised end to end without a
package install.

Select a mode with FAKE_HELPER_MODE:

    ok            start, two output lines, then a result (the happy path)
    bad-seq       the result carries seq 99 instead of the next number
    foreign-nonce the result carries a nonce the client did not generate
    no-nonce      the result omits the nonce field entirely
    silent        exit 0 without sending any event
    old-action    a result that rejects the action by name, like a
                  helper whose action table predates it (the version-
                  mismatch wording the client must show instead)
    cancel        like ok, but waits for a {"cancel": true} line and then
                  reports a cancelled result (CANCEL-1)
    old           reads stdin to EOF before starting, like the helper that
                  predates the cancel protocol (CANCEL-1)

The request's nonce is echoed so the happy path is accepted; the action
name only appears in the start message.
"""

import json
import os
import sys


def _emit(payload, seq, nonce=None, *, omit_nonce=False):
    event = {"type": payload.pop("type"), "seq": seq}
    if not omit_nonce:
        event["nonce"] = nonce
    event.update(payload)
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def main():
    mode = os.environ.get("FAKE_HELPER_MODE", "ok")
    action = sys.argv[1] if len(sys.argv) > 1 else "apt-update"

    if mode == "old":
        raw = sys.stdin.read()  # the pre-CANCEL-1 helper's framing
        first_line = raw.splitlines()[0] if raw.strip() else "{}"
    else:
        first_line = sys.stdin.readline() or "{}"

    try:
        request = json.loads(first_line)
    except json.JSONDecodeError:
        request = {}
    nonce = request.get("nonce", "") if isinstance(request, dict) else ""

    if mode == "silent":
        return 0

    if mode == "cancel":
        import select
        import time

        _emit({"type": "start", "message": f"Starting {action}"}, 1, nonce)
        _emit({"type": "output", "line": "working"}, 2, nonce)
        deadline = time.monotonic() + 5.0
        cancelled = False
        while time.monotonic() < deadline:
            ready, _, _ = select.select([sys.stdin], [], [], 0.1)
            if not ready:
                continue
            line = sys.stdin.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("cancel") is True:
                cancelled = True
                break
        if cancelled:
            _emit(
                {"type": "result", "ok": False, "cancelled": True,
                 "message": "Command was cancelled.", "returncode": 130},
                3,
                nonce,
            )
            return 0

    _emit({"type": "start", "message": f"Starting {action}"}, 1, nonce)
    _emit({"type": "output", "line": "line one"}, 2, nonce)
    _emit({"type": "output", "line": "line two"}, 3, nonce)

    result = {"type": "result", "ok": True, "message": "Removed demo-pkg.",
              "returncode": 0}

    if mode == "old-action":
        _emit(
            {"type": "result", "ok": False,
             "message": "Rejected: Unknown action: 'clean-apt'.",
             "returncode": 1},
            4,
            nonce,
        )
        return 0
    if mode == "bad-seq":
        _emit(result, 99, nonce)
    elif mode == "foreign-nonce":
        _emit(result, 4, "00000000000000000000000000000000")
    elif mode == "no-nonce":
        _emit(result, 4, omit_nonce=True)
    else:
        _emit(result, 4, nonce)
    return 0


if __name__ == "__main__":
    sys.exit(main())
