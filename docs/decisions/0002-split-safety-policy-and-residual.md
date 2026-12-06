# ADR-0002: Split safety policy, process execution, and the residual subsystem

## Status

Accepted

## Date

2026-10-10

## Context

`appector/actions.py` had grown past 4500 lines and was still growing. It
contained unrelated concerns side by side:

- the safety policy (which packages may never be removed),
- process execution and the activity log,
- APT, Snap, Flatpak, AppImage and manual-install operations,
- the entire APT residual-configuration purge subsystem.

Three problems followed from that:

1. **Untestable rules.** Policy questions ("may this package be removed?",
   "is this name safe?") were interleaved with subprocess calls, so verifying
   them required mocking execution.
2. **Duplication waiting to happen.** The purge subsystem needs the same
   package-name validation, apt-simulation parsing, and package-list
   formatting as the removal path. Sharing them meant importing across a
   cycle unless they were lifted out.
3. **Review risk.** A change to one subsystem forced a reviewer to reason
   about four unrelated ones in the same file.

## Decision

Split by *concern*, not by size:

| Module | Owns |
|---|---|
| `appector/policy.py` | Pure decisions: blocked/critical package lists, name validation, `is_blocked`, `can_remove*`, `get_removal_risk`. No I/O. |
| `appector/_proc.py` | Process and logging primitives: apt lock serialisation, ANSI stripping, `_run_command*`, `_log_action`. |
| `appector/residual.py` | The residual purge subsystem end to end: previews, gates, backup, purge. |
| `appector/managers/flatpak.py` | Flatpak remotes, installs, `.flatpakref` review, unused-runtime cleanup. |
| `appector/managers/deb.py` | `.deb` review (staging, hashes, control fields, simulation) and batch install. |
| `appector/managers/appimage.py` | AppImage validation, install and batch install. |
| `appector/managers/shared.py` | The small install-source Trash helper used by more than one manager. |
| `appector/actions.py` | Facade composing the managers for the UI plus APT/Snap/removal flows. |

Dependency direction is one-way and acyclic:
`window` → `actions` / `managers.*` → `residual` → `policy` / `_proc`,
with `managers.*` → `shared` / `policy` / `_proc`. The manager modules
never import `actions`, `window` or `ui`.

The single exception is `CONFFILE_LINE_RE`, a dpkg output-format constant
shared by the residual preview and the size estimator in `actions`. It lives
with the code that owns dpkg conffile parsing (`residual`) rather than being
duplicated or moved into a grab-bag module.

## Consequences

- Policy rules can be read and unit-tested without touching the filesystem.
- The residual subsystem — the highest-risk code in the project — is one
  file with one docstring describing its safety model.
- Adding a new package manager no longer grows `residual` or `policy`.
- `actions.py` remains the largest module (~3300 lines). It is still above a
  comfortable size; the next split candidate is the Flatpak surface
  (`install_flatpak_*`, `add_flathub_remote`, `get_flatpak_*`), which is
  cohesive enough to move wholesale.
- `_proc.py` is a private module by the leading underscore: its helpers are
  shared internally but are not a supported external API.

## The window as composition root (A-07)

The dependency sentence above understates `window.py`: `MainWindow` imports
`policy`, `_proc`, `residual` and `actions` directly and drives them, rather
than reaching them only through `actions`. That is deliberate, not drift.

The window is the composition root. It owns user intent, selection and the
sequencing of a flow, and it needs the policy predicates and the activity
log without an extra forwarding layer. The rule that matters is the other
direction:

- policy, process, residual, package-manager and `ui` modules never import
  `appector.window`;
- decisions stay out of widget code: a GTK module may present a policy
  answer, but does not compute one;
- new subprocess, parsing or policy code goes into the module that owns the
  concern, and the window calls it; the window does not grow it.

Enforcing this with import-linter was considered and rejected for now: it
adds a dependency for one direction check that the package layout makes
easy to review, and the remaining extraction work (A-03, A-01) would
reshape the edges it pinned. Revisit if the window ever imports a module
that itself imports UI.

## Verification

The split was validated with the existing suite plus a mutation check that
disables each safety gate in turn (ownership check, resolved-root check,
non-regular-file guard, all three residual caps, the post-backup re-verify,
the option terminators, and the scope filters) and asserts the suite fails.
Every mutation is caught, so the tests genuinely pin the safety behaviour
rather than merely exercising it.