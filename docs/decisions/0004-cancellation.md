# ADR-0004: Cancelling a running operation

## Status

Accepted

## Date

2026-12-06

## Context

The old Cancel button was a lie. `progress_dialog.py` set the task's
`CancelToken` and then immediately repainted the dialog as cancelled, while
the worker thread kept running apt, flatpak or snap. The window could also be
closed during a task, leaving a privileged operation running with nothing on
screen showing it. Nothing ever stopped a privileged helper: `run_helper`
writes one request, closes the helper's stdin and reads events until a
result, so the helper (and the apt it had started) only ended by itself.

Cancellation has to answer three questions the old code never did:

1. What does "cancelled" mean when some items already ran?
2. How is a privileged apt/dpkg step stopped without corrupting dpkg's
   database?
3. What happens to the window while a stop is in progress?

## Decision

### One state machine per flow

`appector/flow.py` owns one `Flow` per operation:

```
IDLE -> PREPARING -> AWAITING_CONFIRMATION -> RUNNING -> SUCCEEDED
  \         \                 \                 |      -> FAILED
   `------ CANCELLED <--------'                 `-> CANCELLING
                                                     -> CANCELLED (nothing ran)
                                                     -> PARTIALLY_COMPLETED
```

- A cancel before RUNNING is instantly terminal, because nothing has been
  mutated yet.
- A cancel during RUNNING enters CANCELLING and is only finished by the
  worker's terminal report. The dialog cannot claim "cancelled" while apt is
  still working.
- A cancellation that had completed items finishes as PARTIALLY_COMPLETED,
  never as CANCELLED, so its summary can list completed, failed and
  not-started items.
- Closing the progress window is allowed only in a terminal state.

### Stopping a privileged apt/dpkg step

The client keeps the helper's stdin open when it supplies a cancel token.
The helper reads one request line, then starts a daemon thread that consumes
the rest of that private pipe looking for `{"cancel": true}`. The thread sets
a `threading.Event` that reaches `_proc.run` through the helper's
`EventStream`, and the terminal result carries `cancelled: true`.

For an APT command the cancel sends **SIGTERM to apt alone**, never to its
process group. apt's own signal handling finishes the package dpkg is
working on and exits before starting the next one, so dpkg is never killed
mid-transaction. If apt has still not exited after
`APT_CANCEL_GRACE_SECONDS` (90 s) **and no dpkg is running**, the group is
killed as a last resort and the message tells the user to run
`sudo dpkg --configure -a` and retry. While a dpkg descendant is running the
grace is extended rather than killing it, up to
`APT_CANCEL_HARD_CAP_SECONDS` (30 min), so a hung maintainer script cannot
block Cancel forever.

After the client asks the helper to cancel it waits `CANCEL_GRACE_SECONDS`
(15 s) for the terminal result; without one it stops the pkexec/helper group
itself and reports an explicitly unconfirmed, possibly incomplete
cancellation.

### Older installed helpers

A helper that predates this protocol reads stdin to EOF before running
anything. If a cancel token is supplied but no start event arrives within
`CANCEL_HANDSHAKE_SECONDS` (45 s), the client closes the pipe so that helper
can run; cancellation for such a helper falls back to stopping its process
group. This keeps a half-upgraded system working instead of hanging until the
one-hour helper timeout.

## Consequences

- The Cancel button can no longer repaint ahead of the work: the state
  machine's terminal states are the only thing that lets the dialog finish,
  and a run that completed items reports PARTIALLY_COMPLETED.
- Graceful apt cancellation is slower than a kill (it waits for the current
  package) but does not leave dpkg half-configured in the normal case.
- Killing the group remains a documented last resort, with the recovery
  command in the result message.
- Adding cancellation to a new action means passing a token to `run_helper`
  and, for in-process batch work, checking it between items; the state
  machine and the protocol do not change.
- The helper's stdin stays open for cancellable actions, which changes the
  protocol framing: one request line, then optional cancel lines. An older
  client that closes stdin still works.
