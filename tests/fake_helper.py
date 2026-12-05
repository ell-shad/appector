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

    try:
        request = json.loads(sys.stdin.readline() or "{}")
    except json.JSONDecodeError:
        request = {}
    nonce = request.get("nonce", "") if isinstance(request, dict) else ""

    if mode == "silent":
        return 0

    _emit({"type": "start", "message": f"Starting {action}"}, 1, nonce)
    _emit({"type": "output", "line": "line one"}, 2, nonce)
    _emit({"type": "output", "line": "line two"}, 3, nonce)

    result = {"type": "result", "ok": True, "message": "Removed demo-pkg.",
              "returncode": 0}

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
