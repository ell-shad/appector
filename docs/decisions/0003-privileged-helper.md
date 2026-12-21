# ADR-0003: A dedicated privileged helper replaces `pkexec sh -c`

## Status

Accepted

## Date

2026-11-14

## Context

Every privileged operation in Appector used to run through one of two
mechanisms:

1. `pkexec apt-get …` — a single-purpose command, but with a polkit prompt
   that shows the user a bare `apt-get` command line, and with the
   environment pkexec sanitizes: `DEBIAN_FRONTEND`, `NEEDRESTART_MODE` and
   friends set in the parent never reach the root process, so conffile
   prompts, needrestart or debconf could hang a run whose stdin is
   `/dev/null` (S5).
2. `pkexec sh -c <generated script>` — the batch removal path. The script
   is a text protocol (`echo APP_MANAGER_START APT pkg`) whose markers any
   package maintainer script can spoof, and the user authorizes a generic
   root shell rather than a named operation (S6). When pkexec is missing,
   both paths silently fall back to running unprivileged and fail late —
   after the purge backup was already made.

The .deb install path had a third problem no amount of client-side hashing
can fix: after Appector verified the staged file, it passed the
user-writable *path* to root (`pkexec apt-get install -- <path>`). The
polkit prompt can sit between the final hash check and root opening the
file, and the owning user can swap the file in that window — running
maintainer scripts of a package the user never reviewed (S1, TOCTOU).
Likewise, the conffile backup ran unprivileged, so root-only configuration
files permanently blocked purges (S9).

## Decision

Appector ships a dedicated privileged helper, `appector-helper`, installed
root-owned at `/usr/lib/appector/appector-helper`, with a polkit policy
(`com.appector.appector.policy`) that defines one action id per operation
so prompts are specific and reviewable:

| Action id | Operation |
|---|---|
| `com.appector.appector.install-deb` | install reviewed local .deb files |
| `com.appector.appector.install-flatpak-ref` | install one reviewed system `.flatpakref` from a root-owned copy |
| `com.appector.appector.remove-apt` | apt-get remove/purge |
| `com.appector.appector.purge-residual` | purge residual configurations (incl. the root-side conffile backup) |
| `com.appector.appector.remove-snap` | snap remove |
| `com.appector.appector.remove-flatpak-system` | flatpak uninstall (system scope) |
| `com.appector.appector.apt-autoremove` | apt-get autoremove |
| `com.appector.appector.apt-update` | apt-get update (refresh the package lists) |
| `com.appector.appector.apt-upgrade` | apt-get install --only-upgrade |
| `com.appector.appector.flatpak-update-system` | flatpak update (system scope) |

Protocol:

- The client (`appector/helper_client.py`) spawns
  `pkexec /usr/lib/appector/appector-helper <action>` and writes **one JSON
  request** to its stdin: action, a random 32-hex nonce, the package
  identities (`name:arch` for APT), the confirmed `Plan` (package ids *and*
  the previewed removal set) and its hash, plus action-specific fields.
- The helper emits **JSON-lines events** on stdout: `start`, `output`
  (streamed process output), action-specific events (e.g. `backup`), and a
  final mandatory `result`. Every event echoes the nonce, so spoofed
  `output` lines from maintainer scripts cannot inject a fake result —
  a missing or mismatched nonce, or a non-consecutive sequence number, ends
  the session instead of being ignored.
- Fail fast: if the helper or pkexec is unavailable, the operation is
  refused with an explicit message *before* any backup or partial work; the
  old "run unprivileged and fail late" fallback is gone.

The helper re-validates everything as root, because everything the client
checked is attacker-controllable up to the moment root acts:

- schema: unknown top-level keys, wrong types, over-long or empty values
  and more than the per-action package cap are rejected;
- names: every package identity must match `policy.SAFE_PACKAGE_ID_RE`;
  snap and Flatpak ids their own grammar;
- policy: `policy.is_critical_apt_package_name` and the critical metadata
  rules for every APT identity; the cascade cap (`APT_MAX_REMOVALS`);
- plan binding: the request carries the confirmed plan; the helper
  recomputes its hash, re-runs the APT simulation itself, and refuses when
  the re-simulation grew beyond the preview (S4 enforced at root);
- for `install-deb`, the helper never installs a user-writable path: it
  opens each source once with `O_NOFOLLOW` + a regular-file check, copies
  into a root-owned 0700 staging directory while hashing, compares the
  digest to the reviewed SHA-256, and runs `apt-get install` on the
  root-owned copies only (S1);
- for `purge-residual`, the conffile backup runs as root into the invoking
  user's state directory (located via `PKEXEC_UID`/`SUDO_UID`), then the
  copy is `chown`ed to that user; the rc state and the multiarch rule are
  re-verified as root immediately before the purge (S2/S9);
- the environment is set by the helper itself: `DEBIAN_FRONTEND=
  noninteractive`, `NEEDRESTART_MODE=a`, `APT_LISTCHANGES_FRONTEND=none`,
  `LC_ALL=C`, plus `-o Dpkg::Options::=--force-confold -o Dpkg::Options::=
  --force-confdef` (S5) — pkexec's sanitized environment no longer matters;
- no shell is ever involved: commands are argv lists (`shell=False`), the
  APT lock is taken by the helper, and all subprocesses run with
  `start_new_session=True` so a timeout kills the whole process group.
- **simulate-to-execute window (S-07):** `--simulate` reads dpkg state
  without mutating it, so there is an unavoidable gap between the
  previewed simulation and the real run (another package manager, a
  concurrent dpkg run). The helper does not claim the preview is binding
  across that window: it re-simulates immediately before executing, and
  the real run fails loud — non-zero exit with apt's own stderr streamed
  to the client — when the dpkg lock is busy or state drifted. A busy
  lock is never reported as success and never silently retried.

The helper runs only as root (`os.geteuid() != 0` → refuse), reads the
request once from stdin (capped at 1 MiB before parsing, S-08), writes one
journal/syslog line per executed handler — action, package list, invoking
uid (S-06) — and exits after one action.

## The simulate-to-execute window (S-07)

The helper never trusts the client's simulation. It re-runs
`apt-get --simulate` itself, recomputes the plan hash and refuses when the
result no longer matches the confirmed preview. That still leaves a window:
between the helper's simulation and its real `apt-get` call, another package
manager can change the package database, and apt offers no way to hold the
dpkg lock across "verify, then execute".

Appector therefore fails loudly instead of pretending to be atomic:

- if the world changed, apt/dpkg's own dependency resolver refuses or
  resolves differently and exits non-zero; the helper returns that exit code
  and output as a failure, and nothing is retried automatically;
- the plan binding protects against the helper executing *more* than the user
  approved, not against apt legitimately resolving the approved operation
  against newer data; the user sees the failure and must re-preview;
- the metadata gate re-reads `Essential`/`Priority` from dpkg immediately
  before a removal and fails closed, so the most consequential part of the
  decision is made as late as possible;
- the APT/dpkg lock is not probed in advance and never waited on. If another
  manager holds it, the command fails immediately with apt's own lock
  message; the update-check refresh recognises that message and names the
  lock holder instead of echoing raw output.

## Consent boundaries for snap and Flatpak (S-03)

The plan binding above applies to APT, where one confirmed action can remove a
cascade of dependencies: the hash proves the helper executes exactly the
previewed transaction. Snap and Flatpak actions have no such cascade — they
name exact refs — so the **polkit prompt is recorded as the consent boundary**
for `remove-snap`, `remove-flatpak-system` and `flatpak-update-system`:

- the ids come from the scanned inventory, and the helper validates every one
  against its own grammar (`SNAP_NAME_RE`, `FLATPAK_REF_RE`) before acting, so
  a request cannot smuggle a ref the prompt did not name;
- each of those operations has its own polkit action id with an `argv1`
  binding, and its message names the operation being authorized;
- the helper journals action, outcome, invoking UID and package ids (S-06), so
  the authorized set is recorded after the fact;
- what the user approves is exactly “these refs, in this scope”. A server-side
  plan hash would add no information the prompt does not already carry, because
  for these managers the preview *is* the selected ref list.

This resolution covers exact-ref operations only. A future snap or Flatpak
action with cascading effects (for example removing a runtime other apps still
use) must adopt the APT-style plan binding before it ships.

`install-flatpak-ref` is the one file-carrying system action: the user
reviews a `.flatpakref`, the client sends the staged copy's SHA-256, and the
helper copies the source into root-owned staging while hashing it, refuses a
digest mismatch, and runs `flatpak install --system` against the root-owned
copy only. Its consent boundary is therefore both the polkit prompt and the
digest, which binds the prompt to the exact reviewed bytes.

## Consequences

- Polkit prompts now name the exact operation ("Install reviewed Debian
  packages", "Remove APT packages …"), not a shell command.
- The .deb install TOCTOU is closed at the only place it can be closed:
  inside the root process.
- Root-only conffiles no longer block residual purges.
- Running from a source checkout without the packaged helper now refuses
  privileged operations with a clear message instead of silently
  degrading — a deliberate behaviour change; install the .deb (or set
  `APECTOR_HELPER` to the helper path for development).
- The helper shares the policy/plan code with the client (`appector.policy`,
  `appector.plans`, `appector._proc`), so the root-side rules cannot drift
  from the client-side ones; it is unit-tested with injected hostile inputs
  (`tests/test_helper.py`).
- The old `_build_privileged_script` / `_execute_privileged_script` text
  protocol and every `pkexec sh -c` call are removed (S6).

## Verification

- Unit tests feed the helper hostile requests (option-like names, newlines,
  oversized lists, wrong nonce, non-root, unknown keys) and assert refusal
  without executing anything.
- The `install-deb` handler is tested with a swapped source file between
  "review" and install: the hash comparison refuses it.
- The polkit policy is validated in CI against the DTD (`xmllint`) when
  available.

## Amendment (S-03): Consent model for Snap and Flatpak operations

APT operations carry a consent-plan binding: the client previews the full
removal cascade, the user confirms it, and the helper re-simulates and
re-checks the same set before executing. No equivalent "diff" exists for
Snap or system-scope Flatpak removals — the package manager either knows
the package or not; there is no cascade to preview.

**Decision:** for `remove-snap` and `remove-flatpak-system`, the **polkit
authorization prompt is the sole consent boundary**. The helper validates
each package identifier against `policy.SAFE_PACKAGE_ID_RE` and the
per-action package cap, but does not require a confirmed plan object. This
is consistent with how both upstream package managers themselves treat
privilege: `snap remove` and `flatpak uninstall --system` both require root
(or polkit) with no additional preview step.

This design is a deliberate scope limit, not a gap: the safety properties
the reviews demand (no arbitrary-code injection, no name spoofing, named
polkit actions visible to the user) are all present. A richer batch-undo
or preview-before-remove capability for Snap/Flatpak would belong in a
separate ADR when the complexity warrants it.

## Amendment (S-1): authorization defaults (roadmap phase 0.5)

The original policy set `auth_admin_keep` for all eleven actions on every
subject class. R2 S-1 flagged that a briefly-cached consent is the wrong
default for exactly the operations whose polkit prompt is the consent
boundary: one authentication in a session could be replayed for a later
removal or install the user never saw a prompt for, `allow_inactive` cached
consent for a session that was not even focused, and `allow_any` let a
remote session authorize at all.

**Decision** (adopted — the UX cost is one extra prompt per distinct
operation inside a batch):

| Subject class | Value | Rationale |
|---|---|---|
| `allow_any` | `no` | A remote session never authorizes the helper; Appector is a local GUI. |
| `allow_inactive` | `auth_admin` | A local but inactive session authenticates every time — no caching for a session that is not focused. |
| `allow_active` (install/remove/purge/autoremove) | `auth_admin` | Every operation that changes the installed package set prompts on **every** run: the prompt names exactly the operation being authorized, so consent can never be replayed from an earlier one. |
| `allow_active` (update actions) | `auth_admin_keep` | `apt-update`, `apt-upgrade`, `snap-update`, `flatpak-update-system` keep the briefly-cached consent: they are low-risk, a check-and-update pass touches several of them in sequence, and the background check (`interactive=False`) never reaches polkit at all. |

The split is enforced in CI at both ends:
`tests/test_packaging.py::test_authorization_defaults_match_the_reviewed_matrix`
parses the source policy on every run, and the VM `pkaction` test asserts the
same matrix against the installed file.

Consequences:

- a mixed batch removal can now prompt once per package manager (APT, Snap,
  Flatpak) instead of once per session — deliberate; each prompt names its
  own operation;
- Phase 3's self-install (`install-deb`) authenticates on every run, which
  is what hardens the path R2 §6 priority 1 flagged;
- a background or unattended flow can never inherit a cached removal
  consent, because no removal consent is ever cached.
