# Changelog

All notable changes to Appector will be documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions use the application's Debian-compatible version order.

A release heading may carry a suffix. A heading marked `Prerelease` is
published as a GitHub pre-release, which GitHub excludes from
`/releases/latest`; Appector's in-app update check reads that endpoint and
therefore cannot see pre-releases.

## [0.7.0] - 2026-12-30

### Added

- Quick-access header buttons for the two Tools destinations reached for
  most — **Storage health…** and **Clean up…** — action-linked to the same
  actions as the menu items, so they share behaviour and shortcuts;
  `<Ctrl><Shift>S` now opens Storage health and is listed in the shortcuts
  window alongside the other labels.
- A dismiss button on the scan warning bar. AdwBanner has one action
  button and no close button of its own, so the × rides at the bar's left
  edge and hides with the bar. The dismissed set of problems is
  remembered in `ui.json`, so neither a refresh, a later operation nor
  the next launch repeats a warning the user already put away — a
  *different* problem (a source that starts failing, a tool that goes
  missing) is news and shows again.

### Changed

- The **Clean up…** chooser stays open between cleaners: activating a row
  dispatches and leaves the chooser in place (the cleaner's own dialogs open
  above it), so one pass over several options no longer reopens it for every
  choice. Pressing `<Ctrl><Shift>C` again raises the open chooser instead of
  stacking a second one; Cancel, Escape and the header close button still
  dismiss without dispatching.
- Batch removal streams the privileged transaction live: each output line
  mirrors into the status label and is queued for the Details pane, which
  expands when the run finishes — the dialog no longer sits silent for
  minutes while snap, Flatpak and APT run.
- Development and debug-symbol packages (`-dev`, `-dbg`, `-dbgsym`) no longer
  match the critical-package prefix rule, so APT may autoremove leftovers
  such as `libsystemd-dev` without the run being blocked. Only prefix
  matches are relaxed: an exact critical name still wins, and the runtime
  names behind the same prefixes (`libsystemd0`, `linux-image-*`) stay
  critical.
- The full GTK test suite now runs on every pull request under Xvfb with the
  release environment (`dpkg-deb`, `gpg`), so the tagged run is a formality
  rather than a first execution — the gap through which v0.6.0's flow-gate
  failure reached its tag.

### Fixed

- The **Install** button was dead for every selected file: the dialog's
  state handler unpacked four of the five buckets
  `classify_install_paths` returns (the offline `.flatpak` bundle was
  added later), so choosing a `.deb` — through **Browse files…**, a drop
  into the dialog or a drop on the window — raised before the button was
  ever enabled. All five buckets are read now, and the status line counts
  `.flatpak` bundles too.
- The **Remove** button in a details window — Storage Health's included —
  never started a removal: the handler set the in-progress flag around the
  dispatch, which tripped `start_removal`'s own guard on its first line, so
  every click returned without reaching a flow.
- Batch removal no longer fails as a whole when one package goes wrong:
  the confirmed plan is re-bound to the remove/purge operation at consent
  (the preview built it before the purge checkbox existed, so the
  client-side plan check refused every batch purge), dpkg's flagged
  conffile records (`newconffile`, `-`, `nonexistent` and flags such as
  `remove-on-upgrade`) are parsed instead of refusing the whole pre-purge
  backup, a refused APT batch retries one package at a time inside the same
  privileged run, Flatpak uninstalls one ref per run so an unknown ref
  cannot cancel the group, and each app is labelled with its own outcome —
  falling back to the group label when an older helper emits none.
- Residual previews list the conffiles they can parse instead of aborting
  the listing on one odd line.
- Reinstalling a `.deb` whose exact version is already installed says so
  up front — an informational **Already installed** dialog — instead of
  staging, hashing, security-scanning and simulating the whole review
  and then reporting "Installation finished" for a transaction that
  changed nothing. Any doubt (an upgrade, another architecture, an
  unreadable control file) still goes through the full review, in the
  GUI and the CLI alike.
- Plan confirmations no longer hang on **"Estimating space to be
  freed…"** with the confirm button disabled forever: the APT removal
  from a details window (Storage Health's rows among them) and four
  maintenance plans — disabled Snap revisions, conffile restore,
  undo-purge and enable-repository — never supplied the estimate the
  dialog waits for. Each fills the row now: a real measurement where
  space is freed, an explicit "No space is freed…" where the operation
  frees none.
- The **Marked** and **Name** columns are no longer offered in the
  Columns chooser: hiding either makes the table meaningless, so both
  are always shown — and a saved layout from an older build that hid
  them is corrected on restore instead of honoured.

## [0.6.0] - 2026-12-28

### Added

- Headless read-only commands: `appector list`, `appector updates` and
  `appector leftovers` print the same reports as the GUI (with `--json` for
  scripts) without touching the network or requiring privileges; documented
  in the README and a new man page.
- `appector install` headless verb: installs by package name or `.flatpak`
  bundle through the same plan-bound chain as the GUI, with desktop and man
  documentation; drag-and-drop and MIME/CLI installs join the same path.
- Storage-health Tools page: a read-only aggregation of disk usage topped by
  a squarified treemap of the biggest space consumers.
- Cleanup phases behind the **Clean up…** chooser: a curated cleaner
  catalogue with a safe walker (APT clean, user trash, temp files,
  thumbnails), plus the folders left behind by uninstalled apps — shown per
  app, with an opt-in auto-remove after uninstall.
- Post-removal report: after a batch, one dialog says what was removed, what
  was kept and what was left behind.
- System-scope leftovers of uninstalled apps, and removal of disabled Snap
  revisions through snapd's own `snap remove --revision` command — both
  plan-bound confirmations with a root-side re-check.
- Changelog pane behind every "Update available" flag: the package's own
  `apt changelog` rendered in-app before you update.
- Type-ahead filter in the Clean up chooser, and update-all controls with
  the auto-clean pass moved off the main loop.
- Every launcher of a multi-app package now appears as its own row.
- `<Ctrl><Shift>C` opens the Clean up… chooser; shortcut labels are pinned
  to the surfaces they open.
- The main table remembers its layout: column widths, visible columns and
  sort order survive restarts.

### Changed

- Background update checks are now on by default (they were opt-in in 0.5.0).
  **Settings…** still holds both toggles and the interval, and with both off
  Appector makes no background network requests of its own.
- An Updates column in the main table replaces the per-row badge.
- The three cleanup menu entries are now a single **Clean up…** chooser, a
  closable dialog with a type-ahead filter.
- The APT safety limit is a one-shot override instead of a dead end. A
  simulation over the limit (100 packages) adds a warning to the preview,
  and the four confirm dialogs — single removal, marked batch, autoremove
  and residual purge — confirm by name ("Remove anyway" / "Purge anyway").
  The consent is folded into the confirmed plan's hash at the destructive
  press and re-checked by the client gate, the helper and the root side,
  every override is logged as `over_cap=1`, critical packages remain
  non-overridable, and the helper validates the flag strictly.
- Restore hardening and a single auto-clean policy from the post-0.5.0
  review follow-ups.

### Fixed

- Failures rendered through the silent `.error` class showed as plain white
  text; they now carry their error styling.
- Discovery of installed `.deb` apps no longer breaks when a package's first
  desktop file is malformed.
- python-apt's cache progress no longer leaks onto stdout, keeping headless
  output clean.
- The two failure messages curated from the bug screenshots now read as
  sentences you can act on.

## [0.5.0] - 2026-12-21

### Added

- Opt-in background update checks. **Settings…** in the main menu stores two
  toggles and a Daily/Weekly interval, both off by default; a one-time first-run
  prompt offers to enable them. With both off Appector makes no background
  network requests of its own.
- Background checks for installed-app updates. The first run waits for the
  first scan, then respects the interval, a small random delay, metered
  connections, the single-operation flow gate and an in-flight guard. Results
  survive restarts, partial failure names the failed source while keeping the
  others, and the **Has updates** filter and per-row badge make the report
  reachable. **Review** re-runs the interactive check for freshness, and
  **Refresh package sources…** remains a separate explicit privileged action.
  AppImage and manually installed apps are not covered.
- Background Appector self-update checks. Appector first reads the locally
  configured signed APT repository (package lists only, no network or
  authentication) and offers the upgrade through the existing `apt-upgrade`
  helper flow. Without an APT source it falls back to GitHub's latest-release
  endpoint with bounded metadata reads, `ETag`/`If-None-Match` caching and
  rejection of drafts/pre-releases, and can download the exact release assets
  `appector_<version>_all.deb`, `SHA256SUMS` and `SHA256SUMS.asc` into a
  private cache with host allowlists and size/deadline caps. Before any install
  is offered it checks the manifest against GitHub's own digest, verifies the
  detached signature when `gpgv` and the shipped keyring are available, and
  reads the `.deb` metadata with `dpkg-deb` (right package, architecture,
  version newer than installed). The release notes, size, digest and source
  are shown before explicit consent hands the package to the ordinary
  plan-bound package review.
- Signed release checksums: the release workflow signs `SHA256SUMS` into
  `SHA256SUMS.asc` inside the `public-release` approval environment and
  publishes both; the package ships the matching archive public key at
  `/usr/share/keyrings/appector-archive-keyring.gpg`, verified at build time
  against the committed keyring.
- Portable inventory backup and restore (Layer 1). **Backup → Create backup…**
  writes a schema-1 JSON manifest (`kind`, host, version, settings subset,
  staged marks, app rows and AppImage launcher pointers) atomically with mode
  `0600`, optionally gzipped. **Restore from backup…** treats the file as
  untrusted input (size caps, regular-file/no-symlink reads, kind/schema gate,
  per-entry package-id validation and duplicate collapse), compares it with a
  live scan into installed/missing/unavailable groups, and restores through
  plan-bound helper actions `apt-install`, `snap-install` and
  `install-flatpak-system`. APT restores simulate first and pin recorded
  versions where they resolve (falling back per package with a warning); user
  Flatpak installs and AppImage re-copies stay unprivileged, and AppImages are
  only copied from an existing local file — never downloaded. Settings and
  staged marks restore with plain user-only writes, and the original backup is
  never modified.
- Flatpak/Snap application-data backup and restore (Layer 2). Manual backups
  inventory existing Flatpak `~/.var/app/<id>` and Snap
  `~/snap/<name>/common` directories and archive each with caches excluded
  into a `<backup>.data` sidecar of `.tar.gz` files, capped at 256 MiB per
  archive and 1 GiB total. Restore unpacks archives last, unprivileged, only
  into their recorded destinations under the user's home, rejects unsafe
  archive members and leaves every existing non-empty destination untouched.
- Root-owned pre-purge conffile backups under `/var/backups/appector/<uid>/`
  with manifest completion state, newest-10 retention and a 500 MiB total-size
  cap. Complete backups can be restored from **Cleanup & residuals… → Browse…
  → Restore conffiles…**, and **Undo last purge…** restores the newest purge;
  both preview the exact packages and paths, require confirmation and
  authorization, resolve backups root-side, enforce the destination allowlist
  and reject unsafe manifest backup paths.
- **Tools → Enable APT repository…** and the plan-bound `enable-apt-repo`
  helper action: HTTPS-only URLs without whitespace are validated client- and
  root-side, the signing keyring is downloaded before anything is written, and
  the source line with `signed-by=` and keyring are written atomically.
- Auto-scheduled inventory backups in the backend: opt-in settings
  (`auto_backup`, interval, retention count, directory), a GLib timer with
  random delay and flow-gate retry, timestamped
  `appector-auto-backup-YYYYMMDD-HHMMSS.json` files, and retention of the
  newest N scheduled backups. Not yet exposed in the Settings dialog and
  inventory-only (no app-data archives).
- AppImage `.upd_info` sections are read with a bounded ELF reader (seeking
  only headers, string table and section payload instead of reading a
  multi-hundred-megabyte image into memory) and preserved in backups. AppImages
  are still not offered as selectable updates because Appector has no updater
  for them; stale persisted AppImage update entries are dropped on restore.
- Performance and UI work: update-source checks run concurrently (APT,
  Flatpak user/system and Snap), scans display results incrementally as each
  source finishes, and a scan cache shows previous results immediately while a
  background refresh runs. The main menu is compact with Backup and Tools
  submenus, Settings is an `Adw.Dialog`, the About dialog carries **Check for
  Appector updates…**, the Installed column is always shown, and Snap entries
  are classified from their visible `.desktop` launchers.

### Security

- Strict privileged-helper request validation: booleans and options are
  type-checked instead of truthiness-coerced, every mutating request is bound
  to its exact plan action (including batch remove/purge and install plans),
  and `.deb` installation carries a hash-bound plan that the helper
  re-simulates against its root-owned copies and refuses on identity drift,
  unexpected removals or package-set changes.
- Polkit policy tightened: `allow_any` is `no`, `allow_inactive` is
  `auth_admin`, and all mutating actions use `auth_admin`; only the four
  low-risk update actions (`apt-update`, `apt-upgrade`, `snap-update`,
  `flatpak-update-system`) keep `auth_admin_keep`.
- Cancellation now reaches every active APT, system-Flatpak and user-Flatpak
  update group, and a shutdown coordinator intercepts window close/quit while
  an operation is running: the user can keep working or cancel and exit, which
  propagates cancellation, waits for the operation's terminal report and
  reaps children before saving state and quitting. Package configuration is
  never interrupted mid-dpkg.
- Restore and purge-backup helper actions are plan-bound `auth_admin`
  operations: manifest and archive sizes are capped, backup paths are resolved
  against the root-owned backup root and rejected on traversal, conffile
  restores write only into allowlisted system directories, and app-data
  archive names/members are validated before unprivileged extraction.

### Changed

- Shared update grouping/validation and a shared `confirm_flow()` dialog
  helper remove duplicated flows; root-side backup logic is consolidated in
  one helper; remaining APT/dpkg subprocess calls in scanners and updater route
  through the unified process runner with serialization against the APT lock.
- Update-check results are grouped and counted per source with local counters,
  so concurrent checks cannot skew counts; settings, scan cache and update
  status persist atomically under the XDG state directory.
- Release packages are now covered by a signed `SHA256SUMS.asc` manifest in
  addition to GitHub provenance attestations; `SECURITY.md` documents the
  trust chain, backup semantics and key rotation.
- Documentation and packaging: README, `SECURITY.md`, roadmap and metainfo
  updated for the 0.5.0 features; German desktop/metainfo/polkit strings
  remain.

### Fixed

- The APT repository publish workflow could race the release workflow on a
  tag push and fail with HTTP 404 while downloading release assets. It now
  waits (bounded) for the `.deb` and `SHA256SUMS` to appear before verifying
  checksums and publishing.
- Flatpak update checks query each enabled origin remote of installed refs
  independently, skipping unused, disabled or removed remotes and reporting
  failures by remote name without hiding healthy remotes' updates.
- AppImages are no longer reported as selectable updates, and APT ownership
  parsing accepts partial `dpkg-query -S` output on exit status 1 while
  skipping its diagnostics; Snap apps with desktop launchers are classified as
  GUI apps instead of components.
- Phase 6 review fixes: restore planning no longer raises `TypeError` for
  app-data arguments, validation and client wrappers for the three new
  protocol actions match the helper's schema, app-data restore uses the
  sidecar instead of destructively copying live directories, scheduled backup
  naming and retention now agree, and `enable-apt-repo` validates URLs and
  downloads the keyring before writing anything.
- The Settings dialog has a pinned readable width, the Installed column is no
  longer hidden by stale view state, and dialogs show a single framework close
  control instead of duplicate close buttons.

## [0.4.2] - 2026-12-12

### Fixed

- Autoremove always failed with "Plan action does not match autoremove." when run
  through the privileged helper. The preview built the plan as
  `Plan(action="autoremove")` while `validate_request` demanded the helper action
  id `apt-autoremove`, so every autoremove request was refused before it could
  run. The helper now checks the transaction kind — the name the plan checks on
  both sides of the protocol already use — and a regression test sends the
  client's real preview plan through the real validation.
- The scheduled APT repository refresh failed when its job was re-run: the first
  attempt's `github-pages` artifact was still attached to the run, so
  `deploy-pages` refused to choose between the two and the rebuilt metadata never
  reached GitHub Pages (issue #86). The Pages artifact is now named after the run
  attempt, which gives every attempt exactly one artifact to deploy.

## [0.4.1] - 2026-12-11

### Fixed

- The "Mark all" (+) and "Clear" buttons in the Selection group, and the
  Ctrl+A / Ctrl+Shift+A shortcuts, only said "mark_all_visible is not
  implemented yet". The `win.mark-all` and `win.clear-marks` actions looked for
  `mark_all_visible` and `clear_all_marks` on the window, and neither method
  existed; both now call the marks controller.
- Purging leftover APT configuration failed with "stdout and stderr arguments
  may not be used with capture_output". `scan_leftover_configs` passed
  `stderr=subprocess.PIPE` next to `capture_output=True`, so Python raised a
  `ValueError` before `dpkg-query` ran and the purge dialog never opened.
- A Snap update failed with "Snap update failed: error: access denied (try with
  sudo)" and no password prompt. Appector ran `snap refresh` as the user; it
  now runs it through the privileged helper, with a new `snap-update` polkit
  action, like APT and system Flatpak updates.
- Closing the CSV or JSON export save dialog showed "Export failed:
  gtk-dialog-error-quark: Dismissed by user (2)". The cancel check accepted GTK
  codes 0 and 1 and missed 2, so a dismissal looked like a failure.
- The Name column took all the spare width and would not keep a dragged width,
  while the other dividers only traded space with it. Name was the expanding
  column, and GTK gives spare width to expanding columns on every allocation.
  Every column now sizes to its content and the user's drag; only the last
  visible column expands, so the table reaches the window edge. Saved column
  widths are no longer restored: the save called a GTK method that does not
  exist, so no width was ever stored.
- A column divider could be dragged until the column had no width at all, which
  hid the column and its title. GTK 4 has no minimum-width property for a
  column, so the fixed width that a drag writes is now kept at 48 px or more.
- The table stopped at the width of its content and left an empty strip of
  window after the last column. The last visible column now takes the remaining
  width; the dividers of the columns before it still set their own width.

## [0.4.0] - 2026-12-11

### Added

- A successful install now closes its progress dialog. Both install finish
  handlers (file batch and Flatpak app-ID batch) called `close()` while the
  dialog still refused to close (it only allows that once the work is marked
  finished), so the dialog and its disabled Close button stayed on screen after
  "Installation finished". It is finished first, then closed. The file-batch
  path is covered by the new Xvfb test; the Flatpak app-ID path has the same
  fix but no test of its own.
- File icons are decoded once. A bounded LRU in `appector/ui/icons.py`, keyed by
  path and pixel size, backs `set_image_from_icon`, so rescanning or marking a
  row no longer re-reads the same PNG for every rebuild. A file that fails to
  load is retried next time instead of staying a blank icon for the session.
  Theme icon names are left to GTK's own theme cache.
- The window's action rules live in one place. `appector/ui/sensitivity.py`
  derives which actions are available from the counts the window already
  tracks, and the selection bar, the marked-items bar and the context menu all
  read that table instead of each computing `count > 0` at its own call site.
  A blocked mark still cannot enable a removal preview. The first step of the
  flow-coordinator work; a handler can still toggle a button
  directly until the coordinator owns the state.
- `tests/test_ui_lifecycle.py` now drives AppImage installation through the
  window: the real progress dialog and finish handler, with only the installer
  and async dispatch stubbed. A successful install closes the dialog and names
  the installer's message before rescanning; a failed one keeps it open reading
  "Failed." with the message in the details view.
- Cancelling a running operation: the progress dialog stays on
  "Cancelling…" until the worker reports a terminal state, cannot be closed
  while work runs, and batch removal, available updates, orphaned-package
  cleanup and single-item APT, Flatpak and AppImage removals pass a cancel
  token down to the helper or command runner. Single-item Flatpak removal
  from the details card now actually runs (user installs directly, system
  installs through the helper) instead of telling the user to use batch
  removal, and every details-card removal opens a cancellable progress
  dialog before its card can become non-closable. A helper cancel
  message stops apt between package operations (SIGTERM to apt only, and only
  once no dpkg is running: apt forwards a signal it receives to dpkg, which
  would abort the current package half-way and leave `dpkg --audit` reporting
  it, so a running dpkg defers the signal, up to a hard cap) and reports a
  terminal `cancelled`; the client stops the helper
  group if it does not answer within 15 seconds, with a `dpkg --configure -a`
  hint. A partial batch is reported as "Stopped" with completed, failed,
  cancelled and not-started counts, never as fully cancelled.
- Executed GUI lifecycle tests (`tests/test_ui_lifecycle.py`) run under Xvfb
  in CI: they build the real `MainWindow` and drive startup, refresh, a
  finished and a failed scan, the search debounce, view switching and close
  (state written to `ui.json`), application activation, and the cancellable
  progress dialog's lifecycle (Close blocked while running, Cancel waits for
  the worker, partial stops read "Stopped (partial).", closing a running
  dialog cancels it). They skip where GTK or a display is unavailable. The
  dialog's `closed` handler no longer touches its widgets once the dialog is
  being torn down; doing so crashed the Xvfb run. The same suite covers the
  rows: selecting one and several rows, the action bar's Mark/Unmark, the row
  checkbox, activating a row into a real details dialog, and a rescan keeping
  the selection on the same apps. It drives the list model and the window's
  own handlers, not synthetic pointer events. One test chains the removal
  workflow — mark, preview, confirm, execute, refresh — with only the
  destructive call and the disk-size estimate stubbed: it checks the plan the
  confirmation dialog displays (selection, no invented dependency cascade,
  the policy's risk row per item), that confirmation stays disabled until the
  estimate lands, that confirming runs the plan through the progress dialog
  with purge off, that successful items are unmarked and the state file
  cleared, that the progress dialog closes, and that a rescan is requested. A
  second case covers a mixed batch — one success, one failure, one cancelled
  with the cancel token set — and checks the dialog says "Stopped (partial)"
  (never "Cancelled."), that no "Removal finished" message is shown, that
  only the successful item is unmarked so the others can be retried, that each
  result line and the summary reach the details view, and that the refresh is
  still requested. An all-failure batch is covered too (no cancel): the dialog
  reads "Failed." with an empty bar and stays closable, no "Removal finished"
  message appears, every mark survives, each failure and the summary reach the
  details view, and a refresh is still requested. The APT dependency preview is
  covered as well: the "Preparing removal" dialog shows "Checking APT
  dependencies…" while the worker runs, the preview carries apt's complete
  removed-package cascade and warnings, the purge checkbox is a real widget
  that is off by default, and ticking it passes `purge=True` and the confirmed
  simulation plan to the executor. A partially blocked batch is covered too: a
  policy-refused package never reaches the dependency worker, a refused package
  id is filtered out by `blocked_keys` before the plan is built, only the
  surviving item is listed (with only its own removal cascade), both drops are
  explained in the warnings, the executor receives only the survivor, and the
  dropped marks stay staged. The branch where the preview drops every item is
  covered too: the dependency dialog is dismissed, no plan is built, nothing is
  executed or refreshed, the "APT batch removal blocked" message carries apt's
  output plus each blocked name and reason, and the marks survive.
- A disposable `vm-integration` CI job installs the built `.deb` in a
  throwaway Ubuntu container and runs `tests/test_vm_integration.py`
  (`APPECTOR_VM_INTEGRATION=1`): it checks the installed helper, policy and
  launcher, drives the real helper over its protocol, and cancels a real
  `apt-get remove` during a fixture package's `prerm`, asserting apt is
  signalled rather than dpkg, the maintainer script finishes, the result is
  `cancelled`, and `dpkg --audit` is clean. The job then records `dpkg -L`,
  purges the package and runs `PackageRemovalTests`, which fails if any file
  the package owned survives, if the launcher, helper, polkit policy, desktop
  entry, metainfo, man page, documentation or icons are still present, if
  `/usr/lib/appector` outlives it, if dpkg kept control files, or if
  `dpkg --audit` reports an inconsistency. The module skips everywhere else.
- The table can show an optional Installed column, toggled from the View
  menu and remembered in `ui.json`.
- The primary menu has a Quit item backed by an application action.
- A spinner in the header runs for the whole scan, from the refresh request
  until results are shown or the scan fails.
- A failed scheduled APT repository refresh now opens a GitHub issue assigned
  to the repository owner, and adds to that issue while it remains open, so
  the failure that would let the archive expire reaches a person instead of
  staying a red run nobody looks at.
- CI now verifies the APT repository the way apt consumes it: it backfills
  the real release assets, builds a signed copy, runs the pre-publish
  verify gate, and drives `apt-get update` against the result in an
  isolated apt root, so a repository apt cannot use fails at PR time.
- APT risk decisions now use real dpkg metadata: a scan attaches one batched
  `dpkg-query` result (Essential/Priority/Section) to every APT entry, so the
  details and batch-confirmation risk badges block essential and base-system
  packages by their actual metadata instead of by name lists alone.

### Fixed

- A batch APT preview that is blocked no longer carries an executable plan.
  `prepare_apt_batch_preview` built the plan as soon as the simulation
  succeeded, before the confirmation, critical-package and size checks ran, so
  a blocked preview could hand a plan to a batch that still contained other
  managers' apps. The plan is now only built for a simulation that survived
  every check.
- A partially blocked APT batch now explains every dropped item in the
  confirmation. The safety-policy skips already produced a count, but an item
  apt's own preview refused disappeared from the plan without a word; each one
  is now listed with the reason the preview gave (`"<name> was dropped from the
  plan: <reason>"`).
- Removing Appector no longer leaves files behind. Running the packaged app
  or the privileged helper as root made Python cache bytecode in
  `/usr/lib/appector`, which dpkg does not own, so that directory survived
  `apt-get purge`. The launcher sets `PYTHONDONTWRITEBYTECODE=1` and the
  helper stops bytecode caching before it imports Appector; the disposable
  container job now purges the package and fails if anything it shipped is
  still on disk.

### Changed

- CI now runs on pushes to `freebuff/**` working branches as well as `main` and pull
  requests, so the Xvfb lifecycle job and the disposable `vm-integration` container job run
  before an agent branch is merged instead of only when a pull request opens.
- The built `.deb` is now verified as an installation would see it:
  `scripts/verify-deb-package.sh` (run by CI) checks that the helper ships at
  `/usr/lib/appector/appector-helper` owned by `root/root` with mode 0755,
  that the launcher and polkit policy have the expected permissions, that
  nothing is group- or world-writable, that no `__pycache__`/`.pyc` ships,
  and that the packaged helper and policy are byte-identical to the reviewed
  sources. `tests/test_packaging.py` pins every polkit action ID to the
  helper's allowlist and fails if any action could be authorized without
  authentication.
- Internal: CI's coverage gate rose from 42% to 52% (the suite measures 55%
  on a headless runner). `main.py` is now measured too — it is GTK-free and
  tested — and the four GUI modules still excluded from the report are
  documented in `pyproject.toml` with the reason (they import `gi` at module
  level and are built for real by the `ui-smoke` job under Xvfb).
- The batch confirmation dialog now explains each risk instead of only
  badging it: every blocked, high, medium or low item shows the policy's
  reason underneath, and the dialog says how many selected items have no
  elevated risk instead of dropping them silently. The rows come from the
  new GTK-free `policy.removal_risk_rows()`.
- Internal: removed code that nothing referenced — an unused shell-join helper,
  an unused export summary and regular-file check, an unused package-owner
  wrapper, an unused field-code pattern, a `Plan` identity helper, a
  documented-but-never-implemented reverse-dependency placeholder, and the
  legacy batch-confirmation dialog handler. No behaviour changes.
- Snap entries are classified from the snap's own metadata instead of its
  name. Appector reads the `apps` block of `snap.yaml`: a snap that declares
  no apps is a component, a snap with a desktop entry is a GUI app, and a
  snap whose apps have no desktop entry is a CLI tool listed under System.
  Real apps such as `gnome-calculator` and `gnome-text-editor` are no longer
  mistaken for components and hidden from the Apps scope. If the metadata
  cannot be read, the snap stays in Apps rather than disappearing.
- Flatpak installs are now judged by exit codes. A non-zero `flatpak install`
  is reported as a failure even when its output contains "already installed",
  so the result no longer depends on flatpak's translated wording. Apps that
  are already installed are recognized first with `flatpak info` — for app
  IDs, for `.flatpakref` files (which name their ref) and in the batch
  summary. Installing a remote `.flatpakref` *URL* for an app that is already
  installed now shows flatpak's own error rather than a silent success.
- AppImage installs report a structured status: `install_appimage` returns an
  `AppImageInstallResult` whose `status` is `installed`, `already-installed`
  or `failed`, and the batch summary is built from that status instead of
  matching a message prefix.
- Internal: unexpected failures in the engine no longer disappear silently.
  Scanner lookups catch only the errors they can raise (missing or
  unreadable files, a package that left the apt cache, an unexpected
  metadata shape), and failures at the scanner boundary, in the helper's
  action handler, the Flatpak-remote probe, the needrestart hint reader and
  backup pruning are logged at WARNING instead of being dropped.
- `.flatpakref` installs now use the bytes that were reviewed: the file is
  copied to private staging while being hashed at review time, user installs
  use that copy, and system installs go through a new `install-flatpak-ref`
  helper action that copies it again as root, verifies the digest and
  installs only the root-owned file. The confirmation shows the GPG key, and
  `Url`/`RuntimeRepo`/`GPGKey` endpoints must be plain HTTPS without
  embedded credentials.
- Internal: the `.deb` review/install and AppImage install code moved out of
  `actions.py` into `appector/managers/deb.py` and
  `appector/managers/appimage.py`, with the shared install-source Trash helper
  in `appector/managers/shared.py`; the window imports the manager modules
  directly (ADR-0002).
- Keyboard and screen-reader access: the scope buttons and package-source
  filter chips can be reached with Tab again, the mark checkbox is keyboard
  focusable and labelled "Mark for removal", the check column header reads
  "Marked" instead of a bare ✓, and both view toggles have accessible
  labels.
- The Version column sorts with Debian version rules instead of plain text,
  so `1.10` follows `1.9` and epochs, revisions, and `~` pre-releases order
  correctly.

### Fixed

- The in-app update check no longer fails when `dpkg` is not installed. The
  release tag is validated by shape and compared with Appector's own Debian
  version comparator, and the fallback is noted in the log; a real `dpkg`
  failure still reports an error.
- A batch purge now makes the conffile backup the confirmation dialog has
  always promised: the helper copies dpkg-registered configuration files as
  root into the invoking user's `purge-backups` directory, refuses the purge
  when a file cannot be backed up, and reports the backup path in the result.
- The update check no longer runs `apt-get update` without root (it could
  never write the package lists). When the cached APT lists are measurably
  old it now refreshes them through the privileged helper's new `apt-update`
  action (one polkit prompt), and still falls back to naming their age when
  no refresh happens.
- When the installed Appector package is older than the app, the helper
  client now says its polkit policy has no authorization for the requested
  action and that the package needs upgrading, instead of reporting a bare
  protocol error. A cancelled authentication prompt is reported as a
  cancellation, with no upgrade advice.
- A refresh blocked by another package manager's lock is reported as such,
  naming the APT lists lock and asking to retry, rather than echoing raw
  `apt-get` output.
- The helper now reads at most 1 MiB of request from stdin and rejects
  anything larger before parsing, instead of reading it all into memory.
- The helper client now stops a helper that runs past `HELPER_TIMEOUT`
  (an hour) and says so, killing its process group so a stuck `apt`/`dpkg`
  goes with it, instead of waiting on it indefinitely.
- APT operations check for a running package manager (apt, apt-get, aptitude,
  dpkg, unattended-upgrades) before asking for authorization, so
  a busy system no longer prompts for a password only to fail on the lock. A
  lock failure after authentication says nothing was changed and to retry.
- Failed installs and leftover purges now report their error on the progress
  dialog instead of raising `AttributeError`: those paths called a
  `finish_batch_results` method the dialog did not define.
- Internal cleanup: the dead `progress.py` windows are gone, the `details.py`
  shim is folded into `appector/ui/details_window.py`, and progress-dialog
  attributes are named `*_progress_dialog`.
- Removed the unused gettext scaffolding (`appector/i18n.py` and its startup
  call): the UI is English-only, so it no longer implies translated strings
  that no catalog provides. The shipped German `.desktop`, metainfo and
  polkit descriptions are static files and remain.
- Update checks: Flatpak `remote-ls` lines without all four columns (headers,
  "No updates.") are no longer listed as updates, every needrestart hint is
  shown instead of only the first, the stale-list note points at a helper
  refresh rather than `sudo`, and a desktop entry's TryExec hides it only
  when the executable really cannot be found.
- Duplicate detection no longer pairs apps just because they share an
  executable name: within one manager both the display name and the
  executable must match, while across managers (e.g. APT vs Flatpak) the
  display name remains the signal.
- Flatpak removal size estimates use the app's recorded installation
  (`--installation=NAME`), so apps from a non-default installation are no
  longer measured with the wrong scope; the details-text guess remains only
  for entries the scanner left without one.
- Conffile lines are parsed up to their trailing 32-hex digest, so
  configuration paths containing spaces are recognised in the leftover
  preview and the size estimate instead of being treated as unparsable.
- The helper re-queries dpkg metadata immediately before removing, purging
  or autoremoving packages and refuses `Essential: yes` or
  `Priority: required/important` ones; a query that cannot be run at all
  fails closed, while a package dpkg does not describe still falls back to
  the static policy lists. Upgrades are exempt from this gate, because
  upgrading core packages is routine security work.
- The leftover-purge dialog no longer hardcodes "10" or the retired
  `~/.local/state/app-manager` path: the summary, prune tooltip and prune
  button all use `RESIDUAL_PURGE_BACKUP_KEEP` and the real backup directory.
- `ui.json` is now written atomically with mode 0600 (temporary file
  beside the target, `os.replace`), so a crash cannot truncate the saved
  view state and a failed save is recorded in the activity log.
- Every helper event now carries a mandatory nonce and a strictly increasing
  sequence number; the client stops the session on a foreign nonce, a
  sequence gap, or a helper too old to send sequence numbers, instead of
  silently ignoring the line.
- `install-deb` only accepts files owned by the invoking user and located
  under their home, `/tmp` or `/var/tmp`; the polkit actions no longer set
  `allow_gui`, since the helper never needs a display.
- The helper writes one syslog line per executed handler
  (`action=… ok=… uid=… packages=…`), so privileged actions are
  auditable with `journalctl`; a rejected request writes none.
- The client refuses to run a packaged helper that is not a root-owned
  regular file with mode ≤ 0755, explaining how to reinstall; the
  `APECTOR_HELPER` development override is exempt.
- A refresh that partially succeeded no longer claims the lists are stale:
  the age is measured again after every attempt, and the failing line is
  still reported.
- The update check only asks for root when the user started it:
  `check_available_updates(interactive=False)` skips the refresh for future
  background checks and keeps the stale-lists warning.
- The install dialog no longer runs `flatpak remotes` on every keystroke: the
  Flathub check is cached per scope and warmed in the background, and the
  leftover-purge preview collects its size estimate and conffile counts in the
  worker instead of on the GTK thread.
- `apt-get autoremove` runs through the same helper command as every other
  APT transaction, so it inherits the non-interactive dpkg conffile options
  instead of prompting or failing with stdin closed.
- Batch removal now enforces the safety policy for user-installed Flatpak
  apps as well as system ones, and results are tracked per installation, so
  the same ref installed for both a user and a system no longer causes one
  removal to be skipped or misreported.
- The grid view keeps its 40 px icons instead of the shared icon helper
  shrinking them to the 16 px list size, **Unmark all visible** now clears the
  visible marks instead of reporting "not implemented", and the residual
  selection dialog keeps one return contract on every path.
- The APT removal preview names the polkit helper that actually runs the
  transaction instead of showing a `sudo` command the user never types.
- Committed test scratch files were removed and `.gitignore` now covers
  them, so probe artifacts cannot land in the tree again.
- Flatpak update listings are parsed from the tab-separated
  `flatpak --columns` output instead of on whitespace, so a version or remote
  name containing a space no longer shifts the listed fields.
- The APT repository no longer expires between releases. Its metadata now
  carries a 30-day `Valid-Until` and a scheduled workflow re-signs and
  republishes it weekly, so `apt update` stops failing with "Release file …
  is expired" (and the "Unable to locate package appector" that follows it)
  whenever releases are more than a week apart.
- The APT pool now really carries the previous releases forward, keeping the
  newest five `.deb`s published, instead of being rebuilt from an empty pool
  because the workflow could not read the previously published archive.
- Versions that were only ever published as GitHub Release assets (0.2.0,
  0.2.1 and 0.3.0; 0.1.0 is a pre-release and stays out of the stable
  channel) are backfilled into the APT pool and listed in the
  index, so a version pin or an old package list no longer 404s. The backfill
  runs both when a release is published and on the weekly refresh. An older
  release whose assets fail verification is skipped with a warning instead of
  blocking a new release or failing the same refresh every week, while the
  newest release is still required: if it cannot be produced the run fails.
- The weekly APT refresh no longer fails on releases whose `SHA256SUMS`
  records `./name`, the form `sha256sum ./*.deb` writes. v0.3.1's manifest
  names `./appector_0.3.1_all.deb`, which the backfill refused as
  unverifiable even though `sha256sum --check` accepted it, so the newest
  release could not be published and the metadata was never re-signed.
- `apt update` no longer prints "Skipping acquire … doesn't support
  architecture 'amd64'": the repository now lists `Architectures: all amd64`
  and publishes `main/binary-amd64/Packages` as a copy of the `all` index, so
  an amd64 host acquires an index for its architecture instead of being warned
  that the repository does not support it.

## [0.3.1] - 2026-11-15

### Fixed

- The "Install apps" dialog opens again (Ctrl+O, the main menu item, and
  every file-open route). The dialog builder extracted in 0.3.0 never
  returned the dialog it built, and its presenter then used an argument
  form that a plain `Gtk.Dialog` does not accept, so the whole install
  flow crashed before anything appeared.
- "Remove marked" works again (button, `Ctrl+Delete`, and the context
  menu entry). The batch confirmation dialog crashed while being
  constructed: `set_show_title_buttons()` does not exist on
  `Adw.HeaderBar`, and the asynchronous disk-estimate row started before
  the confirm button existed. The app details window had the same header
  crash and opens again.
- A new UI smoke test constructs the real dialogs, and CI plus the
  release checks run it under Xvfb with the system Python, so broken
  dialog construction now fails the build instead of silently
  disabling features.

## [0.2.1] - 2026-10-10

### Added

- Appector is now published to a signed APT repository, so `apt upgrade` and
  Ubuntu Software Center can offer Appector updates. Adding the repository is
  a one-time setup; see "Installing from the APT repository" in the README.
  The repository is signed with a dedicated OpenPGP archive key whose public
  half is committed to the repository and can be reviewed in a pull request.
  Releases are published from GitHub Pages by a workflow that refuses to
  publish an unsigned repository, refuses to publish a pre-release into the
  stable channel, and verifies the signature against the committed public key
  before deploying.
- `scripts/generate-apt-signing-key.sh` creates the archive keypair. It runs
  in a throwaway keyring, so it cannot disturb existing personal keys, and
  it never writes the private key into the working tree.
- `scripts/build-apt-repo.sh` builds the repository layout, the `Packages`
  index, the `Release` metadata, and both the clearsigned `InRelease` and the
  detached `Release.gpg` signature.
- `scripts/release-notes.py` renders release notes and decides pre-release
  status from the changelog heading. The GitHub Release and APT repository
  workflows share it so they cannot disagree about whether a tag is a
  pre-release, which is what keeps a pre-release out of the stable channel.

### Fixed

- Installing a reviewed `.deb` no longer fails with a bare "no such file"
  when the staging area disappears between the review and the install.
  Staging moved from `/tmp` to a per-user cache directory that system-wide
  tmpfiles cleaners do not touch, and a vanished staged copy is rebuilt from
  the original file only when that file still hashes to the reviewed value.
  A changed or missing original is still refused, so the review continues to
  guarantee that only reviewed bytes are installed.
- The Appector update dialog now names the exact package file and shows the
  `sudo apt install ./appector_<version>_all.deb` command, so upgrading no
  longer depends on the user knowing the procedure.

### Changed

- Updated screenshots for the new sidebar scope selector, backup browser, and
  menu layout.

## [0.2.0] - 2026-10-10

### Added

- Architecture decision records in `docs/decisions/` covering the residual
  purge gates and the module split.
- Keyboard shortcuts for previously unbound actions: Cleanup and residuals
  (`Ctrl+Shift+K`), Appector updates (`Ctrl+Shift+U`), export JSON
  (`Ctrl+Shift+J`), and the shortcuts window (`Ctrl+?`).
- Scope selector shortcuts: `Ctrl+1` all items, `Ctrl+2` applications only,
  `Ctrl+3` system items only.
- Unified sidebar scope selector (All / Applications / System items) replacing
  two conflicting visibility toggles, plus tooltips and clearer selection
  buttons.
- Reorganized primary menu into Install, Maintenance, Updates, Export, Tools
  and About.
- Header count label showing visible vs total items, and saved window size is
  re-applied when the window is first shown.
- Per-package deselection step before purging residual APT configurations.
- Read-only purge-backup browser showing manifests, recorded paths, and
  hashes; Appector still performs no automatic restore.
- `--` option terminator on APT/DPKG invocations that take package lists.
- Staged removal marks now persist between sessions in a private
  `marked.json`; removal still requires a fresh preview and confirmation.
- Sidebar section spacing, tooltips, and icon-labelled selection buttons.
- Residual-purge preview now shows conffile counts, sample file paths, APT
  purge simulation output, critical-package warnings, and existing backup
  count.
- Cleanup dialog shows purge-backup retention state, file counts, and
  offers prune-old-backups.
- Grid view now shows version and duplicate badges to match the table view.
- New `tests/test_residuals.py` covering residual validation, simulation
  gating, post-backup re-verification, conffile parsing, destructive-path
  guards, mark persistence, and backup handling.

### Changed

- `appector/actions.py` split into focused modules: `policy.py` (safety
  decisions), `_proc.py` (command execution and logging), and `residual.py`
  (APT residual purge). See `docs/decisions/0002`.
- Manual and AppImage removal now requires, before any unlink: an
  allowlisted root, at least one level below that root, ownership by the
  current user, and a regular file or symlink.
- Icon-only header controls and the search entry carry explicit accessible
  names; the empty state offers a "Clear filters" action when a filter is
  active.
- Release status (pre-release or full release) is now taken from the
  changelog heading instead of the version number, so a release intended for
  the in-app update check is not silently hidden as a pre-release.

### Fixed

- Fixed a `TypeError` on the window's `map` handler that silently prevented
  the saved window size from ever being applied.
- Every action with an accelerator is now listed in the shortcuts window,
  generated from a single shortcut table so the help cannot drift from the
  real bindings.
- Backup wording no longer implies missing data: the cleanup dialog reports
  backup count and copied-file count separately, and a backup with no files
  explains that dpkg registered no conffiles for those packages.
- Removed a duplicated app scan at window startup that launched two
  concurrent scan threads.
- Restored `install_flatpak`, which had been merged into the neighbouring
  `simulate_leftover_purge` body and left unreachable after its return.
- Fixed the shared conffile pattern so size estimation matches every record in
  multi-line dpkg output instead of none.
- Scope filtering and "hidden by filter" mark cleanup now agree, so marks are
  no longer dropped for entries that are still visible.
- Flatpak unused-runtime preview fails instead of showing a possibly wrong
  preview when the confirmation prompt is not recognised.
- Removed unreachable leftover-purge and sidebar helpers that were never
  wired to a widget, plus superseded confirm-response handlers.
- APT package lists are passed after `--` so a package name can never be
  parsed as an option.
- Residual purge is gated by an APT `--simulate purge` check, aborts when
  the simulation reports packages beyond the selection, and re-verifies dpkg
  rc state after backup to close the reinstall-then-purge TOCTOU window.
- Residual backup and size estimation share one conffile parser (including
  `obsolete` entries), validate package names, use `--` plus `LC_ALL=C` for
  dpkg queries, and enforce per-batch file-count (2000) and size (100 MiB)
  caps with automatic pruning to the newest 10 backups.
- Manual/AppImage removal now resolves parent symlinks, refuses non-regular
  files, and treats symlink links as link-only deletions.
- Debian package install re-hashes staged files after the second APT
  simulation to close the swap-between-simulation-and-install window.
- Leftover scanner uses a timeout, `LC_ALL=C`, and package-name validation.
- Prevent removal of Appector and the legacy `app-manager` package.
- Activity logs and staged marks are written with user-only permissions.
- Update versions are compared using Debian's version rules and release URLs
  are validated.
- Stopped tracking `appector/__pycache__/` bytecode and third-party agent
  tooling in git.

## [0.1.0]

### Added

- Initial GTK desktop application package.
- Manual check for stable updates through GitHub Releases.
- Show local Debian package metadata, file hash and APT transaction preview
  before installation.
- Generate GitHub build-provenance attestations for release Debian packages.
## [0.3.0] - 2026-11-14 — security and data-safety remediation (review round 1)

### Security
- **S2**: residual APT identities are now `name:arch`; purges are refused
  when another architecture instance of the same package is installed
  (multiarch protection), before and after the conffile backup.
- **S3**: plain-HTTP `.flatpakref` URLs and plain-HTTP repositories declared
  inside ref files are refused; `.flatpakref` files are reviewed before
  installation and re-checked for changes; app-ID installs pass the Flathub
  remote explicitly; the `Url=` fallback install was removed.
- **S4**: every removal/autoremove/upgrade execution is bound to the plan
  the user confirmed — re-simulations that grew, critical packages, or
  update transactions containing removals are refused. Autoremove and
  updates previously ran with no gate at all.
- **S7**: unified process runner — non-UTF-8 output no longer fails
  exit-0 commands, timeouts kill whole process groups (with a root-side
  `timeout` under pkexec), output is bounded, cancellation is supported,
  `LC_ALL=C` is forced, pkexec argv carries the non-interactive settings.
  The activity log escapes newlines (no forged log lines), uses timezone
  aware timestamps, and rotates at 1 MiB × 3.
- **S8**: standalone AppImage removal goes through the same
  allowlist/ownership/regular-file validation as managed removals;
  launcher ownership uses exact desktop-key values; symlink-parent escapes
  are resolved and refused.
- **S9**: conffile backup parents are created without following symlinks;
  backups for purges that never start are discarded; pruning deletes
  incomplete backups first and keeps the newest 10 *complete* ones;
  root-only conffiles can be skipped behind an explicit, logged choice.
- **S10**: CSV export escapes formula-injection cells; exports are atomic,
  0600, and include exec/details/duplicate columns.

### Fixed
- **F1** Flatpak install dates are used instead of discarded; **F2** real
  Flatpak display names and ID-based duplicate identity (no more
  "Client"/"client" false duplicates); **F3** `normalize_exec` handles
  quoted paths and wrapper commands; **F4** APT installed-state uses
  `${db:Status-Abbrev}` `ii` and `name:arch` keys; **F5** history.log
  parsing handles `(version, automatic)` and falls back to
  `/var/lib/dpkg/info/<pkg>.list` mtimes; **F7** the desktop parser honours
  `[Desktop Entry]` group boundaries, TryExec, ShowIn and Type;
  **F15/F16** shared helpers have single definitions (enforced by test);
  batch-removal progress reaches 100% and an APT backup failure no longer
  aborts Snap/Flatpak removals.
- **F6**: all scanner subprocesses carry timeouts, dpkg ownership lookups
  are batched, scans run in parallel, and each source reports status
  (ok / tool-missing / failed); marks are no longer pruned for sources
  that failed to scan.
- **F8**: APT source labels work on Debian/Mint/Pop!_OS/Raspbian; PPAs are
  matched on their launchpad host.
- **F10**: manual scanner marks CLI-only executables as non-GUI, uses
  common per-user tool directories, derives removal paths from the
  resolved Exec target only, and classifies browser, game and
  compatibility-layer launchers.
- **F11**: Flatpak installation scope comes from the recorded installation
  name; "already installed" detection uses `flatpak info` exit codes.
- **F14**: XDG_STATE_HOME/XDG_CACHE_HOME are honoured with one-time
  migration from the legacy `app-manager` directories (old data kept).

### Removed
- Duplicate `_parse_apt_simulation_removed_packages`,
  `_format_package_list`, `_deduplicate_package_ids`,
  `_split_safe_package_ids` and `SAFE_PACKAGE_ID_RE` definitions; the
  `Url=` flatpakref fallback; the substring APT "high risk" heuristic.

### Changed
- `appector --version` and the root-refusal check no longer require GTK;
  files can be passed on the command line (`appector foo.deb`) and are
  routed into the install flow (HANDLES_OPEN).

### Privileged helper and UI correctness (phases 2–3)

### Added
- **ADR-0003 and the privileged helper**: `appector-helper` (installed
  root-owned at `/usr/lib/appector/appector-helper`) with a per-operation
  polkit policy; strict JSON request schema, root-side re-validation,
  nonce-echoing JSON-lines events; `appector/helper_client.py` fails fast
  when the helper or pkexec is missing. .deb installs, APT
  remove/purge/autoremove/upgrade, Snap and system-Flatpak removals, and
  the residual purge (including its conffile backup) all run through it.
- `appector/ui/` package: `run_async` worker plumbing (errors surfaced,
  tracebacks logged, controls always re-enabled), the cancellable
  `TaskProgressDialog`, and the scrollable `ConfirmPlanDialog` whose
  "also removed" list is never truncated.

### Changed
- Batch confirmation shows the full dependency cascade and exact file
  paths, computes the disk estimate in a worker, and disables Remove while
  the plan is loading or blocked; Cancel has the default focus.
- `Ctrl+Delete` replaces the bare `Delete` shortcut; mark-all/remove-marked
  ignore activation while a text entry has focus.
- Cancelling an export file chooser no longer reports an error; search
  text is markup-escaped.

### Removed
- Every `pkexec sh -c` call, the `APP_MANAGER_*` text protocol, and the
  silent unprivileged fallbacks when pkexec is unavailable.

## Unreleased — review milestones completed (phases 3–5 continuation)

### Added
- Scan-status banner naming failed or missing sources, with a per-source
  details dialog (F6/U8); PACKAGE SOURCE filter chips with live counts (U9);
  a redesigned details card with risk badge and duplicate collisions (U9).
- Structured .deb review: maintainer scripts, setuid files, /etc/apt paths
  and systemd units extracted per package and shown in a structured dialog
  (F13/U10); .flatpakref review dialog.
- AppImage install hardening: type-1/type-2 magic validation, content-hash
  identity, atomic copy and launcher writes (F9).
- i18n scaffolding (gettext, APECTOR_LOCALEDIR); German desktop strings.

### Changed
- The update check refreshes APT package lists first and reports
  /var/run/reboot-required and needrestart output (F12).
- The residual-purge confirmation simulates off-thread and shows the full
  plan on the confirm dialog (U1/U2).
- libadwaita 1.5 is the declared minimum (Depends + metainfo) (U4).
- The APT repository publishes the attested release artifact (never
  rebuilt), retains the newest three pool releases, and signs metadata
  with Valid-Until and Acquire-By-Hash (S12).

### Fixed
- dpkg ownership lookups crashed every call (stderr mixed with
  capture_output) and parsed `dpkg -S` output inverted — APT desktop
  files were listed as Manual entries; verified against the real
  dpkg-query.
- Search input no longer refilters on every keystroke (debounced) and the
  list keeps selection and scroll position across rescans (U8).
