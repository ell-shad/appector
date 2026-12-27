# Appector — Merged Implementation Roadmap

**Merged from:** four independent review drafts, all reviewing `main` @ `78a40f7` (v0.4.2):

| ID | Source draft | Weight in this merge |
|---|---|---|
| **R1** | `appector-code-review.md` (Security/Quality/Performance + Designs A & B) | Primary source for feature designs (settings, auto-check, self-update download, backup schema); most line-grounded |
| **R2** | `Appector v0.4.2 – Code Review, Update Mechanism and Backup Proposal.md` | Primary source for polkit/release-signing findings (S-1…S-7) and perf gaps |
| **R3** | `CODE_REVIEW_REPORT.md` | Usable only in part — its architecture description does not match the repository (see §1); valid points retained (opt-in defaults, rate-limit caching, single in-flight guard, aggregated notifications) |
| **R4** | `appector-review-report.md` | Primary source for the P1 safety findings and the phased backup/update layering |

**Merge rule:** findings verified against the working tree are marked ✅; findings marked ⚠️ were not independently re-verified and must be confirmed during implementation; contradictions between drafts are resolved explicitly in §9. Every roadmap item carries its source references for traceability.

---

## 1. Source reconciliation (what survives, what does not)

### 1.1 Verified in the repository at `78a40f7`

| Finding | Source | Evidence |
|---|---|---|
| P1-A: `purge` flag is truthiness-coerced, not strictly validated; plan action not bound to the remove/purge flag | R4 §3.1 | `appector/helper.py:214` — `normalized["purge"] = bool(request.get("purge", False))`; `handle_remove_apt` (`helper.py:646`) derives `action` from `request.get("purge")` without checking `plan.action` |
| P1-B: update cancellation not propagated to APT / system-Flatpak / user-Flatpak groups | R4 §3.2 | `appector/actions.py:915` (`apt_upgrade`) and `:934` (`flatpak_update_system`) omit `cancel=cancel` although both accept it (`helper_client.py:556,563`); `:947` omits it from `_run_command_stream` (accepts it, `_proc.py:545`); only `snap_update` passes it (`:931`) |
| P1-C: `.deb` install has no root-side transaction re-simulation / plan binding | R4 §3.3 | `handle_install_deb` (`helper.py:521–554`) stages + hashes, then runs `apt-get install` directly — no `--simulate`, no install-plan payload (contrast `handle_remove_apt` at `:648` which does re-simulate) |
| S-1: every polkit action uses `auth_admin_keep` for `allow_any`/`allow_inactive`/`allow_active` | R2 §2.2 | `helper/com.appector.appector.policy` — all 11 actions |
| Background app-update check exists but is unwired | R1 §6, R2 §4.1 | `actions.check_available_updates(interactive=True)` at `actions.py:481`; only caller of `interactive=False` is `tests/test_regressions.py:1116` |
| No settings store exists | R1 §6 | No `settings.py`; precedents are `ui.json` / `marked.json` via `paths.write_private_json` |
| Leftover one-off script present | R2 §3.2 | `scripts/patch_phase2_helper.py` (confirm unused, then delete) |
| Update-check `needrestart` + serial Flatpak checks make background checking expensive | R1 PERF-1/2, R2 Gap 3 | `check_available_updates` runs `needrestart -b` (90 s) every call; `flatpak remote-ls --updates` twice, serially, 120 s each |

### 1.2 Claims from R3 that do **not** match the repository

- ❌ "`appector/services/*`, viewmodels, `apt/` provider layer" — no `services/` or viewmodel modules exist; `apt/` contains only `apt/keys/`. Real layout: `appector/{actions,scanners,helper,helper_client,plans,policy,flow,updater,export,paths,_proc,residual}.py`, `appector/managers/{deb,flatpak,appimage}.py`, `appector/ui/controllers/*`.
- ❌ "Config under `~/.config/appector`" — state lives under the XDG state dir (`~/.local/state/appector`: `ui.json`, `marked.json`, `actions.log`, purge backups).
- ❌ "Dual version comparators drifting" — there is one canonical path: `updater._debian_version` (dpkg subprocess, regex-gated) with a deliberate pure-Python fallback in `models.py`. Not duplication; document it, do not "unify" it into a third implementation.
- ❌ "Duplicated install/removal flow skeleton" — an AST-level duplication pass (R1 §4.1) found exactly **two** trivial duplicated UI bodies; `flow.py` already provides the shared state machine.
- ⚠️ R3 §3.4 "atomic config writes missing" — `paths.write_private_json` is already atomic/0600/O_NOFOLLOW; no work needed.

Everything else from R3 (opt-in defaults, rate-limit-aware caching, single in-flight guard, symlink-safe cache writes, aggregated notification, restart prompt after self-install) is retained where it does not conflict.

---

## 2. Phase 0 — Safety fixes (must land before any automation)

These come from R4's roadmap Phase 0 and gate Phases 1–4 (R4 §1: "close the helper validation issue and update-cancellation gaps before making updates more automatic"; R2 also applies S-1 first because self-update funnels through `install-deb`).

### 0.1 Strict helper validation: `purge`/`options` types + plan-action binding (P1-A)

- **Files:** `appector/helper.py` (`validate_request` ~L123–220, `handle_remove_apt` L639+), `appector/plans.py`, `tests/test_helper.py`.
- **Changes:**
  1. Replace `normalized["purge"] = bool(request.get("purge", False))` with a strict JSON-boolean check: reject strings (`"false"`/`"true"`), numbers, `null`, lists, dicts. Same strictness for `skip_unreadable_backup` and every value in `options` (strict allowlist + strict value types).
  2. Require exact plan binding: `purge=True` ⇒ `plan.action == "purge"`; `purge=False` ⇒ `plan.action == "remove"`. Batch operations get an explicit, unambiguous action model instead of a permissive action set.
  3. Rename the misleading `test_purge_flag_must_be_bool` (it only proves `True` is accepted).
- **Tests (R4 §3.1 + §8):** reject `"false"`, `"true"`, `0`, `1`, `None`, `[]`, `{}` in Boolean fields; both plan/flag mismatch directions; handler-level test proving a malformed/contradictory request never invokes `apt-get purge`.
- **Effort:** ~half day incl. tests. **Sources:** R4 P1-A.

### 0.2 Propagate cancellation to every active update group (P1-B)

- **Files:** `appector/actions.py` L915 (`apt_upgrade`), L934 (`flatpak_update_system`), L947 (`_run_command_stream`) — add `cancel=cancel` in all three; Snap already passes it.
- **Verify:** helper-side/client-side cancellation contract stays consistent (ADR-0004, `helper_client.py` event handling); the final summary must distinguish *cancelled* / *completed* / *not-started* groups; UI must not claim cancellation before the child process actually stops (APT cancel waits for dpkg per `_proc.py` CANCEL-1 — keep that).
- **Tests:** set the token after each manager group has started; assert the subprocess/helper receives it (`tests/test_cancel.py` patterns).
- **Effort:** ~half day. **Sources:** R4 P1-B.

### 0.3 Root-side `.deb` transaction binding + re-simulation (P1-C)

- **Files:** `appector/helper.py` (`handle_install_deb` L521), `appector/managers/deb.py` (client-side simulation already exists L317–540), `appector/plans.py`.
- **Changes:** introduce a versioned install-plan payload (reviewed package identities + simulated install/upgrade/remove effects, SHA-256 bound like removal plans). Helper: stage + hash (already done) → repeat `apt-get --simulate install` against the **root-owned copies** → parse the resulting transaction → refuse on growth, unreviewed removals, or identity drift. On refusal, present the root-side result and require a fresh review.
- This is also a prerequisite for Phase 3 (self-update installs go through `install-deb`) and Phase 4 (restore installs).
- **Tests:** dependency drift after review, unexpected removals, package set changed post-review, exact-file hash mismatch (R4 §8 `.deb` installation row).
- **Effort:** ~1–2 days. **Sources:** R4 P1-C; R2 S-4 note (apply before self-update uses this path).

### 0.4 Application shutdown coordination (P2, grouped here)

- **Files:** `appector/app.py`, `appector/window.py` (~L498–520), `appector/ui/controllers/flow.py`, `appector/ui/tasks.py`.
- **Change:** one app-wide shutdown coordinator inspects `window.coordinator.flow`; while a flow is active, intercept close/quit with a clear choice (keep open / cancel and exit); propagate cancellation to the real child process, wait for its terminal result, reap helper + children, then quit. Never kill dpkg mid-package (existing emergency policy only).
- **Tests:** window close, app quit, session logout, forced destruction during scan / update / install / remove / backup.
- **Effort:** ~1 day. **Sources:** R4 P2 §3.4.

### 0.5 Decision item: tighten polkit defaults (S-1, Medium trade-off)

- Change `install-deb`, `install-flatpak-ref`, `purge-residual` (at minimum) from `auth_admin_keep` to `auth_admin`; set `allow_any`/`allow_inactive` to `auth_admin` or `no` on all actions; optionally keep `auth_admin_keep` only for low-risk update actions (`apt-update`, `apt-upgrade`, `snap-update`, `flatpak-update-system`).
- **Note:** this is a UX-vs-security trade-off flagged only by R2 (R1 treats the plan/hash binding as sufficient). Recommendation: adopt — it is hours of work and directly hardens Phase 3's self-install path. Record the outcome as an ADR note alongside ADR-0003.
- **Effort:** hours. **Sources:** R2 S-1, R2 §6 priority 1.

**Phase 0 exit criteria:** full CI green, all new P1 regression tests pass, no release cut until then (R4 Phase 0 step 6).

---

## 3. Phase 1 — Settings store (shared foundation)

- **New module:** `appector/settings.py` (~60 lines) — R1 §7.1 gives the reference implementation: `DEFAULTS` dict (schema, `auto_check_app_updates`, `auto_check_self_updates`, `auto_check_interval_hours`, `last_app_update_check`, `last_self_update_check`, `available_self_update`, `pending_app_updates`), `load()` with `O_NOFOLLOW` regular-file read + unknown-key filtering, `save()` via `paths.write_private_json`.
- **File:** `~/.local/state/appector/settings.json` (state dir, not `ui.json` — avoids mixing preferences with transient UI state; R4 §5.1 explicitly warns against extending `ui.json`).
- **UI:** "Settings…" section in the primary menu → `Adw.SwitchRow`s for the two auto-check toggles + interval combo (Daily / Weekly). No GSettings (consistent with file-based state; keeps settings backup-able).
- **Opt-in default (resolved conflict — see §9.1; superseded by §13.8):** both auto-check toggles originally defaulted **off**, with a one-time `Adw.AlertDialog` opt-in on first run; they are now **on** by default with a one-time informational notice (R2 §4.2, R3 §6.3).
- **Tests:** round-trip, unknown-key filtering, schema defaulting, corrupt-file recovery.
- **Effort:** ~1 day incl. tests. **Sources:** R1 §7.1; R2 §4.2 step 1; R3 §6.3 table; R4 Phase 1 step 1.

---

## 4. Phase 2 — Background check for installed-app updates

The engine exists (`check_available_updates(interactive=False)` — never prompts polkit, keeps stale-lists warning, skips missing managers); this phase is wiring (R1 §7.3, R2 §4.2, R4 Phase 1).

1. **Scheduler:** new `appector/ui/controllers/auto_updates.py` (~80 lines; R1 §7.3 sketch is the base). After the **first scan completes** (never at startup-block): `GLib.timeout_add_seconds(due + 30, self._run)` where `due = max(0, last_check + interval − now)`; re-arm on completion.
2. **Guards:** skip + retry in 10 min while `window.coordinator.flow is not None`; add a **small randomized delay** (R4 §5.1 step 2) to avoid synchronized fleet checks; skip on metered connections via `Gio.NetworkMonitor.get_network_metered()` (R2 §4.2 step 2); single **in-flight flag** (R3 §6.2).
3. **Silent worker:** `run_async(lambda: check_available_updates(interactive=False))`. Background checks **never** run `apt-get update` / polkit (R4 §4.3). Offer "Refresh package sources" as a separate, explicit, privileged action (R4 §5.1 step 7).
4. **Cost controls (merged perf work):** drop `needrestart -b` from the background path (R2 Gap 3) or run it only when the APT upgrade set is non-empty (R1 PERF-1); give the background check a global time budget in addition to per-command timeouts, showing partial results + last-checked timestamp on expiry (R4 §4.3).
5. **Persistence:** write results to `settings.json` fields (`last_app_update_check`, `pending_app_updates`) plus a status model `not_checked | checking | up_to_date | updates_available | partial | failed` with `last_checked_at` and per-source results (R4 §5.1 step 4). Preserve partial results when one manager fails; on offline failure show last successful check time, not a repeated error dialog.
6. **Presentation:** `Adw.Banner` "N updates available (APT, Flatpak) — Review…" opening the **existing** results dialog (re-run interactive check on click for freshness — R1 §7.3 step 3); optional subtitle/count badge; the per-row "Update available" flag joined on `(manager, id)` now ships as an **Updates** column in the list view (§13.11; the grid keeps its badge) plus the "Has updates" filter chip (R2 §4.2 step 5); **toast/system notification only when the set of update IDs changes**, aggregated, never per-package (R2 step 5, R3 §7.1). Optionally persist `Gio.Notification` when unfocused.
7. **Honesty:** label AppImage/manual apps as not covered by update discovery (R4 §5.1 step 8); keep `pending_app_updates` badge surviving restarts.
8. **Explicitly not built:** auto-*install* of anything (all four drafts agree; banner + one-click review keeps consent plan-bound).

**Tests:** gate-busy skip, timer re-arm, first-run default (off), settings change takes effect, offline state, one-manager failure, no polkit prompt ever (reuse `tests/test_regressions.py:1116` harness), banner count from faked report.
**Effort:** ~1–2 days. **Sources:** R1 §7.3–7.4; R2 §4.2; R3 §7; R4 Phase 1.

---

## 5. Phase 3 — Appector self-update: check → verify → download → consent install

### 5.1 Prerequisites (cheap, do first)

- **3a. Sign `SHA256SUMS` in the release workflow** (detached `.asc` with the existing archive key), ship the public keyring in the package (`/usr/share/keyrings/appector-archive-keyring.gpg`), document key rotation/expiry in `SECURITY.md`. Verification in-app via `gpgv --keyring … SHA256SUMS.asc SHA256SUMS`, falling back to release-page instructions if `gpgv` is missing. — R2 S-4 / §4.3 step 3; closes R1 SC-1 and R4 §5.3's "release integrity caveat". **Effort: ~1 day.**
- **3b. Updater hardening:** bound the metadata response size before JSON parsing; add `ETag`/`If-None-Match` + HTTP 304 handling (keeps us inside GitHub's unauthenticated 60 req/h limit by construction — R1 §7.2, R4 P3); asset list returned from `check_for_update` with strict URL validation (https, host `github.com`/`objects.githubusercontent.com`, path shape `/ell-shad/appector/releases/download/<tag>/`); explicit pre-release policy (the `/releases/latest` endpoint hides them — R2 §4.3 step 5). — R4 §5.5, R1 §7.2.

### 5.2 Preferred path: signed APT repository (detect-only, minimal code)

- Detect whether `/etc/apt/sources.list.d/appector.list` (or the configured source) backs the installed package; query the APT candidate and compare with the installed version. If newer from the signed repo: banner "Update Appector" routed through the existing `apt-upgrade` helper action — **zero new privileged code**, apt's GPG verification is the trust anchor. — R2 option B ("recommended default"), R4 §5.2 ("native APT path first"), R1 Option B (long-term).
- **Do not build** the in-app "add the APT repository" polkit action now (R2 option D) — needs its own ADR; defer.

### 5.3 Fallback path: verified `.deb` download (GitHub Releases)

Flow (merged from R1 §7.2 Option A + R2 §4.3 + R4 §5.3 — they agree; strictest requirements win):

1. **Trigger:** after first scan, if self-update auto-check enabled and interval elapsed → `run_async(updater.check_for_update)`; cache result + ETag in settings; dismissible `Adw.Banner` "Appector X.Y.Z is available — Download & install" (announce, don't nag; menu item stays for manual path).
2. **Download (`updater.download_release_update()`):** exact asset name `appector_<version>_all.deb` **and** `SHA256SUMS` from `assets[].browser_download_url` (never guessed from the tag); reject missing/duplicate/ambiguous assets; size cap (reject > 64 MiB; R1) with `expected_size` from the asset metadata; stream into `$XDG_CACHE_HOME/appector/updates/` (dir `0700`, file `0600`, `mkstemp`/symlink-safe — R1, R3 §6.4); connect/read/overall timeouts; **no redirect off the host allowlist** (R2 step 2, R3 §6.4); cancel button on download.
3. **Verify:** SHA-256 against `SHA256SUMS` **and** against GitHub's own `digest: sha256:` asset field (two independent attestations — R1); once 5.1a lands, additionally `gpgv`-verify `SHA256SUMS.asc` first. Then `dpkg-deb` inspection: package name `appector`, arch `all`, embedded version matches release metadata and is newer than installed (R4 step 4). Discard + hard-fail on any mismatch.
4. **Present:** release notes, size, digest, install source before offering install (R4 step 5).
5. **Install — zero new privileged surface:** hand `{"path", "sha256"}` to the **existing** `helper_client.install_deb` path: root-side `O_NOFOLLOW` staging + hash-while-copying (swapped cache file refused), plus the Phase-0.3 install-plan re-simulation. Explicit user click → polkit prompt (Phase 0.5's `auth_admin` applies) → never silent, never unattended. — R1 §7.2, R4 step 6–7.
6. **Post-install:** toast "Appector updated to <v>" + restart offer/instructions (Gio restart is not portable — R1 sketch; R3 §6.2); documented cache retention policy; log result without private data (R4 step 8).
7. **Explicitly forbidden:** self-replacing binary (`os.replace` of the running package), curl-bash, silent install (R1 §7.2, R3 §6.1, R4 §5.3).

**Tests:** malformed JSON, oversized response, 404/429/5xx, timeout/offline, redirect off allowlist, tag/path mismatch, missing/duplicate assets, checksum mismatch (tamper bytes post-download), `gpgv` missing fallback, interrupted download/partial cleanup, disk-full, wrong package name/version/arch, root-side simulation drift refusal, end-to-end disposable-VM self-update. (R1 §7.4, R4 §5.5.)
**Effort:** 5.1a ~1 day; 5.2 ~0.5 day; 5.3 ~3–4 days. **Sources:** R1 §7.2; R2 §4.3; R4 §5.2–5.5 Phase 2; R3 §6 (retained hardening points only).

**Implementation status (Phase 3, landed on `main`):**

| Item | State | Where |
|---|---|---|
| 5.1a sign `SHA256SUMS` | ✅ | `.github/workflows/release.yml` signs `SHA256SUMS` → `SHA256SUMS.asc` inside `public-release`; `scripts/build-deb.sh` ships `appector-archive-keyring.gpg`; `updater.verify_checksum_signature()` returns `VERIFY_OK/FAILED/UNAVAILABLE` (fail closed — the release-page fallback only when `gpgv` or the keyring is missing) |
| 5.1b updater hardening | ✅ | bounded metadata read, `ETag`/`If-None-Match` + 304, `tag`/`notes` in the check result, `_validated_asset` URL checks, `DOWNLOAD_HOSTS` allowlist |
| 5.2 signed APT repo (detect-only) | ✅ | local `detect_apt_self_update()` / `_parse_apt_policy()`, banner routed through the existing `apt-upgrade` helper, cached offer restored on restart |
| 5.3 verified download | ✅ | `updater.download_release_update()` / `verify_release_update()` / `discard_download()` / `installed_deb_version()`, banner → consent (notes, size, SHA-256, source) → the ordinary plan-bound deb review; `tests/test_update_download.py` |

The end-to-end disposable-VM self-update is a **manual release check**, not an
automated test: it needs a published release and a throwaway machine. Every
other item in the test list above is covered by unit tests
(`tests/test_updater.py`, `tests/test_release_integrity.py`,
`tests/test_update_download.py`, `tests/test_auto_updates.py`).

---

## 6. Phase 4 — Backup Layer 1: inventory manifest + restore plan

All four drafts converge on "portable software-inventory snapshot first"; R1's schema (§9.2) is the most precise and is adopted as the format; R4's three-layer model governs later layers.

### 6.1 Format

Single versioned JSON (`appector-backup-YYYYMMDD.json[.gz]`), R1 §9.2 schema:

- `schema: 1`, `kind: "appector-backup"`, `created_at`, `appector_version`, `host {os_release_id, arch}`, `settings` (restoreable subset), `marks`, `apps[]` (full rows: manager, package_id, name, version, source, installation, exec_name, is_gui_app, category, installed_at), `appimage_launchers[]` (pointers only — no binaries).
- **Untrusted-input rules:** `schema` gates restore (unknown → refuse; newer minor fields ignored, never fatal); every `apps[].manager/package_id` re-validated on load with the *same* regexes the helper uses (`SAFE_PACKAGE_ID_RE`, snap/flatpak rules); no secrets included (state this in docs); atomic `write_private_json`-style write to the user-chosen destination. (R1 §9.2, R4 §6.2 Layer 1 + §6.3 steps 1–2.)
- Human-readable companion: reuse existing `export.py` CSV export (already CSV-injection-guarded). R3's multi-file `.txt` bundle is **not** adopted (see §9.2).

### 6.2 Create

- Two menu items under a new "Backup" section: "Create backup…", "Restore from backup…"; optional "last backup" line in settings. Creation runs in `run_async` off `window.current_apps` (no rescan) — R1 §9.4.

### 6.3 Restore (plan-bound, never silent)

1. Load + validate archive (schema, per-entry regexes, collapse duplicates).
2. Live-scan match in a worker → classify each entry `installed | missing | unavailable` → review dialog with three groups, per-app checkboxes, per-manager counts (R1 §9.3 step 2; R4 §6.3 steps 3–4: compare OS/arch/ecosystem, explain incompatibilities).
3. Build a **Plan** — restore is an installation batch through the existing preview → plan → confirm → helper pipeline:
   - APT missing → new symmetric helper action **`apt-install`** (~60 lines, mirroring `handle_apt_upgrade`: simulate, plan-bind, refuse removals, `apt-get install -y --`) + one polkit action entry; version pinning best-effort with graceful "latest available" fallback + warning list (R1 §9.3 step 3, R3 §8.1 ⚠️).
   - Flatpak → user scope unprivileged as today; system scope → new **`install-flatpak-system`** helper action (same template).
   - Snap → new **`snap-install`** helper action (same template as `snap-update`).
   - AppImage → re-copy from recorded `source_uri` **only if the local file still exists** (never download); else mark `unavailable: source file missing` (R1 §9.3 step 3, §9.5).
4. Write settings + marks (pure `write_private_json`, no privilege) — R1 step 4.
5. Summary dialog: installed/failed/unavailable per manager via existing `describe_exit`; preserve the original backup; log the restore report (R1 step 5, R4 §6.3 step 9).

**Tests:** round-trip (build → write → load → diff), malformed schema, hostile entries (`firefox; rm -rf`, newline in package_id, manager/id-shape mismatch), version drift, classification against faked scans, restore-planner refusal tests, unavailable-version degradation (R1 §9.6, R4 §8 backup rows, R3 §8.1).
**Effort:** ~3–4 days (manifest + dialog + create); ~2–3 days for the three restore helper actions. **Sources:** R1 §8–9; R2 §5.3–5.4 Phase 1; R3 §8.1; R4 Phase 3.

### Implementation status (Phase 4, landed on `main`)

| Item | State | Where |
|---|---|---|
| §6.1 format | ✅ | `appector/backup.py` — schema-1 manifest (`kind`, `created_at`, `appector_version`, `host`, restorable `settings`, `marks`, full `apps[]`, `appimage_launchers[]` pointers), atomic `0600` write (`.gz` optional), untrusted loader (size caps, `O_NOFOLLOW`, kind/schema gate, per-entry validators, shared policy regexes, duplicate collapse, unknown-field drop) |
| §6.2 create | ✅ | Backup submenu in the main menu, `BackupController` (chooser → `run_async` off `current_apps`, no rescan), `last_backup` settings line in the Settings dialog |
| §6.3 restore | ✅ | load + live-scan classify (`installed/missing/unavailable`) → review dialog (three groups, per-manager counts, host warnings) → `appector.restore.plan_restore` (APT simulation, best-effort version pins with per-package fallback + warnings, refusal on any planning error) → helper `apt-install` / `snap-install` / `install-flatpak-system` (plan-bound, `auth_admin` each run, polkit entries) → user-scope Flatpak and AppImage re-copy unprivileged → settings + marks via plain `0600` writes → summary via `describe_exit` + activity-log line; original backup untouched |

Tests: `tests/test_backup.py` (42), `tests/test_restore.py` (40) —
round-trip, malformed schema, hostile entries, version-drift degradation,
classification against faked scans, restore-planner refusals, handler and
validation coverage for the three new helper actions, packaging parity
(`tests/test_packaging.py` enforces policy ↔ `ALLOWED_ACTIONS`).

Not in Layer 1 (documented non-goals, R1 §9.5): no AppImage payloads, no
conffile/Flatpak-data backup, no cloud sync — later layers per R4's
three-layer model.

---

## 7. Phase 5 — Performance, hygiene & refactoring batch

| # | Item | Detail | Sources | Effort |
|---|---|---|---|---|
| 5.1 | Parallelize update-check sources | Run APT/Flatpak/Snap queries concurrently (after confirming each is safe to parallelize; serialize against the apt lock); global time budget; drop `needrestart` from background path | R2 Gap 3, R1 PERF-1/2, R4 §4.3 | ~1 day |
| 5.2 | Incremental scan display | Emit results per source as futures finish instead of waiting for all | R2 Gap 1 | ~1–2 days |
| 5.3 | Scan cache across launches | Persist last scan (state dir, timestamp); show instantly, refresh in background; invalidate on `/var/lib/dpkg/status` mtime, Flatpak/Snap dir mtimes, AppImage dir | R2 Gap 2 | ~1–2 days |
| 5.4 | Extract the two duplicated UI bodies | `check_purge_consent`/`check_consent` and the two `_on_install_clicked` → shared `dialogs.confirm_flow()` | R1 §4.1 | ~half day |
| 5.5 | Error-logging hygiene | `ui_state.load_ui_state` → `except (OSError, ValueError)` + one-line log (mirror marks loader); `flow.py:116,253` transition guards → log instead of silent no-op | R1 EH-1/EH-2 | ~half day |
| 5.6 | Extract root-side backup helper | `_make_user_backup(packages)` shared by `handle_remove_apt` purge path and `handle_purge_residual` (needed again by later backup phases) | R2 §3.2 | ~half day |
| 5.7 | Route stray `subprocess.run` through `_proc.run` | `check_available_updates`, scanners, `flatpak.py` currently bypass the runner (locale, process-group kill, output bounds, apt lock) | R2 §3.2 | ~1 day |
| 5.8 | Shared update grouping/validation | Extract pure `group_and_validate_updates(updates)` used by both `prepare_available_updates()` and `execute_available_updates()` | R4 P2 medium §4.2 | ~half day |
| 5.9 | Remove leftover script | Confirm `scripts/patch_phase2_helper.py` unused → delete | R2 §3.2 | minutes |
| 5.10 | README/docs fixes | Typos ("form", "AppiIage", "FLatpak"), deprecated `apt-key --fingerprint` guidance, update "no background update check" claim to match Phase 1 opt-in | R2 §3.2, R2 §4.2 step 1 | ~half day |
| 5.11 | `APECTOR_HELPER` env override loud logging | Log a prominent audit line whenever used (SEC-1/S-3); optionally refuse outside a dev-checkout allowlist | R1 SEC-1, R2 S-3 | ~1 hour |
| 5.12 | Bandit B603/B607 defense-in-depth | Resolve helper-side tools to absolute paths (`/usr/bin/apt-get`, …); pkexec resets PATH anyway | R2 S-5 | ~1 hour |
| 5.13 | Test-environment fix | `test_pkexec_argv_carries_env_for_older_runner` should patch `os.geteuid` instead of assuming non-root | R2 S-6 | ~1 hour |

Ongoing (not scheduled): incremental decomposition of `actions.py` (extract `managers/apt_removal.py` per ADR-0002 playbook) and `window.py` A-01 extraction — R1 §4.2, R4 §4.2, R3 §4.5. Avoid combining refactors with behavioral changes (R4 §4.2).

---

## 7. Phase 5 — Performance, hygiene & refactoring batch (implementation status, landed on `main`)

| # | Item | State | Where |
|---|---|---|---|
| 5.9 | Remove leftover script | ✅ | `scripts/patch_phase2_helper.py` deleted |
| 5.10 | README/docs fixes | ✅ | `README.md` typo fixes (form→from, AppiIage→AppImage, FLatpak→Flatpak), `apt-key`→`gpg` guidance, background opt-in claim |
| 5.11 | `APECTOR_HELPER` loud logging | ✅ | `helper_client.py:helper_path()` → `_log_action` on override |
| 5.12 | Bandit B603/B607 defense | ✅ | `residual.py:_dpkg_query_command()` + both call sites use resolved absolute path |
| 5.13 | Test-environment fix | ✅ | `test_pkexec_argv_carries_env_for_older_runner` patches `os.geteuid` |
| 5.5 | Error-logging hygiene | ✅ | `ui_state.load_ui_state` `except (OSError, ValueError)` + log; `flow.py` two `InvalidTransition` catches → log instead of silent `pass` |
| 5.4 | Shared confirm dialog helper | ✅ | `appector/ui/dialogs.py:confirm_flow()` — consolidated 4 duplicate consent/flow bookkeeping patterns in `removal.py`, `install_files.py`, `maintenance.py`, `details_window.py` |
| 5.6 | Extract root-side backup helper | ✅ | `residual.py:_backup_user_conffiles()` wraps `_backup_residual_conffiles` + user lookup + chown; `_chown_tree()` moved here; both `handle_remove_apt` purge path and `handle_purge_residual` now use the single shared function |
| 5.7 | Route stray `subprocess.run` through `_proc.run` | ✅ | `scanners.py` dpkg-query calls → `_run_command_raw`; `updater.py` apt-cache/dpkg/dpkg-deb/dpkg-query calls → `_run_command_raw`; APT lock serialization for all |
| 5.8 | Shared update grouping/validation | ✅ | `actions.py:group_and_validate_updates()` — pure grouping function extracted from both `prepare_available_updates()` and `execute_available_updates()` |
| 5.1 | Parallelize update-check sources | ✅ | `actions.py:check_available_updates()` runs APT/Flatpak(user+system)/Snap concurrently in ThreadPoolExecutor; each source computes its own timeout from the shared deadline budget. Flatpak intersects the origin remotes of installed refs with the scope's enabled remotes and runs one `remote-ls --updates <remote>` query at a time (within the shared 120 s scope cap), so a failed remote summary is reported per remote without hiding healthy remotes' updates or contacting unused/disabled remotes. |
| 5.2 | Incremental scan display | ✅ | `scanners.py:scan_all_incremental()` yields per-source results as they complete; `scanning.py:scan_worker()` pushes each to the UI via GLib.idle_add; `populate_apps()` supports incremental merge mode |
| 5.3 | Scan cache across launches | ✅ | `scanners.py:save_scan_cache()`/`load_scan_cache()` persist results to `state_dir()/scan_cache.json` with mtime-based invalidation on `/var/lib/dpkg/status`; `window.py` shows cached results instantly at startup, then refreshes in background |

Not done (larger scope): none — all Phase 5 items are complete.

---

## 8. Phase 6 — Deferred / later (explicit backlog)

| # | Item | State | Where |
|---|---|---|---|
| 6.4 | Auto-scheduled backups | ✅ | `appector/ui/controllers/auto_backup.py` — GLib timer fires at the configured interval, builds a versioned inventory manifest via `build_backup`, writes it atomically to the chosen directory, applies retention (keep N most recent). Opt-in via `auto_backup` setting, defaults off. Scheduled backups use their own `appector-auto-backup-<timestamp>.json` name family so retention actually matches what is written and two backups on the same day do not overwrite each other (the first cut reused the manual backup's dated name, so retention never matched and same-day runs clobbered each other). Inventory only — app-data archiving is not part of the scheduled job. |
| 6.4a | AppImage update metadata | ✅ | `scanners.py:_upd_info_from_elf()` reads the `.upd_info` ELF section from AppImage files and returns the update descriptor URL — bounded: it seeks to the ELF header, section header table, section-name string table and the `.upd_info` payload instead of reading the whole file (AppImages are hundreds of MB to GB, and this runs on every background check), with size caps on each piece. `scan_appimage()` reads `.upd_info` for both integrated and standalone AppImages and stores it in `AppEntry.update_info`. This is inventory metadata only: Appector has no AppImage updater, so `actions.py:check_available_updates()` does **not** report AppImages as selectable updates (the update result dialog states AppImage and manually installed apps are not covered), and stale AppImage entries persisted by older builds are dropped on restore. `appector/backup.py` preserves `update_info` in backups via `APP_FIELDS`. |
| 6.4b | Backup Layer 2 - app data archive/restore | ✅ | `scanners.py:collect_app_data()` inventories the data directories of installed Flatpak (`~/.var/app/<id>`) and Snap (`~/snap/<name>/common`) rows that actually exist, with cache-excluding sizes. `backup.py:archive_app_data()` tars each directory (caches excluded) into a `<backup>.data` sidecar with per-archive/total size caps, `backup.py:extract_app_data()` unpacks one archive with a hardened `data` filter plus a fail-closed member scan, and `validate_backup()` validates the `app_data` section (scope-optional Snap records, safe archive names, duplicate detection). `ui/controllers/backup.py:_create_worker` archives at backup time; `_restore_worker` unpacks archives into the *recorded* paths — a non-empty destination is never overwritten. `restore.py:plan_restore(app_data=…, backup_path=…)` plans the AppData group last. The user-data scanners are no longer scan sources (they collided with real app rows). Still deferred: UI picker, secret warnings, conflict choices (skip/replace/elsewhere), encryption. |
| 6.4e | Snapshot-before-destructive + root-owned backups | ✅ | `residual.py:backup_root_dir()` returns `/var/backups/appector/<uid>/` (root-owned, S-2). `_backup_residual_conffiles()` writes to root-owned dir with `prune_old_purge_backups()` + `_prune_backups_by_total_size()` retention. `_is_allowlisted_system_path()` enforces the destination allowlist. `helper.py:handle_restore_conffiles()` restores conffiles from a named or latest backup (plan-bound, `auth_admin`, manifest-size cap, traversal-safe backup paths via `_safe_backup_file`/`_resolve_purge_backup`). `helper_client.py:restore_conffiles()` wrapper. GUI: every complete backup in the purge-backup browser ("Clean up… → Residual configurations…" → Browse…) carries a **Restore conffiles…** button that previews the recorded packages/paths, confirms behind the flow gate, and runs the helper off the main loop. |
| 6.4g | Undo last operation | ✅ | `helper.py:handle_undo_last_operation()` restores the conffiles of the requested packages from the newest pre-purge backup that contains them, resolved root-side from `residual.backup_root_dir()` (no user-writable setting decides where root reads; the old `undo_backup_dir`/`undo_last_operation` settings were removed as dead). Plan-bound (`auth_admin`), sharing `_restore_conffiles_from_backup` with 6.4e. `helper_client.py:undo_last_operation()` wrapper. polkit: undo-last-operation action entry. GUI: an **Undo last purge…** button in the maintenance dialog's backup row previews the newest backup's packages and runs the undo behind the flow gate. Full dpkg rollback semantics remain deferred. |
| 6.4f | Enable APT repository | ✅ | `helper.py:handle_enable_apt_repo()` writes one `sources.list.d` entry (with `signed-by=` when a keyring is reviewed) and its signing key — HTTPS-only URLs re-validated root-side, newline/injection refused, keyring downloaded before anything is written, both files written atomically. Plan-bound: the plan's package set must be exactly the reviewed URL. `helper_client.py:enable_apt_repo()` wrapper builds that plan. polkit: enable-apt-repo action entry. GUI: **Enable APT repository…** (Tools submenu of the main menu) collects the URLs, validates them client-side against the shared `policy.APT_SOURCE_URL_RE`, previews the exact source line, then runs the helper behind the flow gate. An ADR is still owed before this ships as a supported feature. |
| 6.4h | Provenance attestation in GUI | ✅ | `updater.py:verify_checksum_signature()` verifies `SHA256SUMS.asc` against archive keyring. `SECURITY.md` documents the trust chain. GUI badge shows verified status in update download dialog. |

Tests: `tests/test_appdata.py` (34) — inventory (only existing dirs, cache-excluding sizes, dedup), archiving (sidecar names, missing/oversized/budget refusals, cache exclusion, manifest round-trip), extraction (restore, non-empty destination untouched, traversal/absolute members refused), `app_data` validation (Snap scope-less records, unsafe archive names, duplicates, legacy fields), and `plan_restore` app-data planning (archive group, missing-archive warning, out-of-home refusal, ordering). `tests/test_helper.py` adds `Phase6ActionValidationTests`, `RestoreConffilesHandlerTests`, `EnableAptRepoHandlerTests` and `Phase6ClientWrapperTests` for the three new protocol actions (plan binding, URL injection, traversal, keyring failure, wrapper request shapes). `tests/test_maintenance_controller.py` adds `Phase6ActionGuiTests` for the GUI entry points (menu wiring, nothing-to-undo/restore, plan previews, URL validation, worker/result handling). `tests/test_phase6_updates.py` (18) covers `.upd_info` ELF reading (crafted 64-bit and 32-bit ELFs, negative cases, the bounded-read guarantee that only headers are pulled through `read`, bogus `e_shoff`/`e_shnum` refusals), the guarantee that AppImages are never offered as selectable updates by `check_available_updates`, and `update_info` backup round-trip. `tests/test_auto_updates.py` also covers dropping stale persisted AppImage entries on restore. `tests/test_auto_backup.py` (13) covers the opt-in scheduling gate, retry-while-busy, the `appector-auto-backup-` name family, retention pruning and the worker.

- **Backup Layer 2 — selected user application data:** the archive/restore core is done (6.4b); still deferred: explicit app picker with path/size preview; selected XDG dirs; secret warnings; pre-restore backup; conflict choices (skip / backup-then-replace / restore-elsewhere); encryption via a mature backend (restic/age) **before** any off-device security claim; tar fallback must not claim encryption. (R4 Phase 4 + §6.2 Layer 2; R2 Phase 2/Option 2; R3 Option 3.)
- **Backup Layer 3 — scoped system configuration:** only allowlisted paths (`/etc/apt/sources.list*`, `preferences*`, non-secret keyrings); dedicated narrowly-scoped helper action with plan binding; integrate with Timeshift/Btrfs/Snapper instead of an ad-hoc root copier. Needs its own ADR. (R4 Phase 5, §6.2 Layer 3; R2 Phase 2 §5.4.)
- **Restore UI for conffile backups** (R2 Phase 2; R4 Layer 2/3 overlap): done — the purge backup, retention, root-owned location (S-2), the `restore-conffiles`/`undo-last-operation` helper actions (6.4e/6.4g) and their GUI entry points (per-backup **Restore conffiles…**, **Undo last purge…**) all exist.
- **In-app "enable APT repository" action** (R2 option D): the helper action, wrapper and GUI button exist (6.4f); the ADR deciding whether this ships as a supported feature is still owed.
- **Full dpkg rollback semantics for "undo last operation"** (R3 Option 3, R2 Option 5): conffile-level undo is done (6.4g); package-level rollback remains deferred — messy semantics.
- **Provenance attestation verification in GUI** or full detached signing of release metadata (R4 §5.3) — decide as part of 5.1a's key-rotation doc.

---

## 9. Resolved conflicts between drafts

### 9.1 Auto-check default: **on by default (updated, roadmap 13.8)**

- Original consensus (R1/R4 vs. R2/R3) was opt-in/off by default, but the
  reported product defect is that a normal start shows no update check until
  the menu is used.
- **Current resolution:** both installed-app and self-update background
  checks default **on**, run shortly after the first scan when due, and keep
  the interval/metered/no-auth guards. A one-time informational notice
  replaces the old opt-in prompt; Settings… remains the opt-out. The
  `*_set` settings keys record an explicit choice so legacy opt-in-default
  files migrate once without overriding a deliberate opt-out. Auto-*install*
  remains off regardless.

### 9.2 Backup format: **single versioned JSON (R1 §9.2)**

- R1: single schema-checked JSON archive. R2: schema-v2 of the export. R3: multi-file human-readable bundle (`apt-packages.txt`, …). R4: layered versioned manifest.
- **Resolution:** R1's format as the normative schema (it is the only one with concrete field-level design and restore validation rules); R4's layering as the phasing model; existing `export.py` CSV kept as the human-readable artifact; R3's `.txt` bundle rejected (loses fields, no schema versioning).

### 9.3 Self-update trust: **signed APT repo first, GitHub `.deb` fallback, `SHA256SUMS.asc` as prerequisite**

- R1: Option A now / Option B later. R2: B recommended, C fallback, sign checksums first. R3: sidecar hash download (no signing). R4: APT path primary, download needs "credible publisher-authentication story".
- **Resolution:** strictest-wins merge — 5.1a (sign `SHA256SUMS`) is a prerequisite task, 5.2 (APT-repo detection) is the preferred UX, 5.3 (download) ships only with SHA256SUMS + GitHub digest + `gpgv` + dpkg-deb metadata checks + Phase-0.3 root-side plan binding. R3's "TLS-trust fallback with honest label" is rejected as the end state (may exist only as a temporary step between 5.1a landing).

### 9.4 Settings location: **dedicated `settings.py` / `settings.json`**

- R1 + R4: dedicated settings object. R2: stuff into `ui.json`.
- **Resolution:** dedicated file (R4 §5.1: don't mix preference and transient state; also makes settings trivially backup-able per R1).

### 9.5 "Duplication" findings: **adopt only verified ones**

- Verified: two trivial UI bodies (R1 §4.1), duplicated purge-backup helper block (R2), duplicated update grouping (R4), consent-dialog boilerplate (R3 §4.4 partially).
- Rejected: R3's "dual comparators", "flow skeleton duplication", "URL validation sprawl as a P1" (URL validation is already centralized in `updater.py`; `is_safe_url()` may be folded into 5.1b as cleanup, not a prerequisite).

### 9.6 Sequencing consensus

All four drafts, after reconciliation, agree on this order: **safety fixes → settings → background check → self-update → backup → hygiene/perf**, with R4's Phase 0 as the hard gate and R2's `SHA256SUMS` signing as the cheap early win inside Phase 3.

---

## 10. Merged test matrix

| Area | Required cases | From |
|---|---|---|
| Helper validation | `purge`/`options` wrong types (strings, ints, null, list, dict), plan/flag mismatch both directions, unknown keys, malformed identities, request size limits, handler never invokes `apt-get purge` on malformed request | R4 §8, §3.1 |
| APT removal | remove plan cannot execute purge; purge plan cannot execute remove; re-simulation grows; package becomes critical or installed concurrently | R4 §8 |
| `.deb` install | changed source bytes, unexpected dependency/removal set, changed root-side simulation, wrong package identity/version/architecture, staging failure | R4 §8, R1 §7.4 |
| Update cancellation | cancellation during each manager's active command; partial success; remaining groups not started; helper timeout and reap | R4 §8, §3.2 |
| Shutdown | close window, app quit, session shutdown during scans, updates, install, remove, backup | R4 §8, §3.4 |
| Auto-update | no check before UI ready; interval + randomization respected; never requests polkit; gate-busy skip; timer re-arm; stale APT lists; offline; 429; partial manager failure; metered skip; in-flight guard | R1 §7.4, R4 §8, R2 §4.2 |
| Settings | round-trip, unknown keys, schema defaulting, corrupt file, first-run defaults | R1 §7.4, §3 |
| Updater download | malformed JSON, oversized response, 404/429/5xx, timeout, redirect host mismatch, tag/path mismatch, exact asset match, duplicate/missing assets, checksum parse edge cases, interrupted download, partial cleanup, disk full, wrong package metadata, digest/gpgv failure | R1 §7.4, R4 §5.5/§8, R2 §4.3 |
| Backup inventory | round-trip, malformed schema, hostile entries, version drift, classification vs faked scans, unavailable package versions, corrupt JSON, unknown manager | R1 §9.6, R4 §8, R3 §8.1 |
| Data backup (Phase 6) | symlink/path traversal, unreadable files, collisions, permissions, disk full, interrupted archive, hash mismatch, restore-to-alternate-folder | R4 §8 |
| CI/platform | GTK smoke, VM integration, Ubuntu/Debian matrix, Snap/Flatpak present+absent, XDG custom paths, architectures; `test_pkexec_argv…` runs uid-independently | R4 §8, R2 S-6 |

---

## 11. Explicit non-goals (consensus of all four drafts)

1. No unattended/silent root installs or auto-install of updates (R1, R2, R3, R4).
2. No self-replacing binary / curl-bash updater — `.deb`/DPKG path only (R1, R3, R4).
3. No full-system backup (timeshift/rsync/dd clone) inside Appector — integrate with snapshot tools instead (R1 §9.5, R3 §8.4, R4 §6.2 Layer 3).
4. No cloud sync of backups — plain file, user chooses destination (R1 §9.5, R3 §8.4).
5. No copying AppImage payloads or Flatpak/Snap app data into the Layer-1 backup (R1 §9.5).
6. No cron/systemd-timer scheduling — in-app GLib timers only (R3 §7.2, R1 §7.3).
7. No big-bang rewrite of `window.py`/`actions.py`/`scanners.py` — incremental extraction only (R1 §4.2, R4 §4.2, R3 §4.5).
8. Never advertise the pre-purge conffile backup as general recovery (ADR-0001; R1 §9.5, R4 §6.1).

---

## 12. Traceability index

| Roadmap item | Sources |
|---|---|
| 0.1 strict purge/plan validation | R4 P1-A §3.1 |
| 0.2 cancellation propagation | R4 P1-B §3.2 |
| 0.3 `.deb` install plan binding | R4 P1-C §3.3 |
| 0.4 shutdown coordination | R4 P2 §3.4 |
| 0.5 polkit `auth_admin` tightening | R2 S-1, R2 §6 |
| 1 settings store | R1 §7.1, R2 §4.2.1, R4 Phase 1.1, R3 §6.3 |
| 2 background app-update check | R1 §7.3–7.4, R2 §4.2, R3 §7, R4 Phase 1 |
| 3.1a sign SHA256SUMS | R2 S-4/§4.3.3, R1 SC-1, R4 §5.3 |
| 3.1b updater hardening (ETag, size cap, assets) | R1 §7.2, R2 §4.3.1, R4 §5.5/P3 |
| 3.2 APT-repo-aware self-update | R2 option B, R4 §5.2, R1 Option B |
| 3.3 verified download + consent install | R1 §7.2, R2 §4.3, R4 §5.3 |
| 4 inventory backup/restore | R1 §8–9, R2 §5.3–5.4, R3 §8.1, R4 Phase 3 |
| 5 perf/hygiene batch | R1 §4.1/EH/PERF, R2 §3/Gaps, R4 §4.2, R3 §3.2/§4 |
| 6 deferred backlog | R2 Phase 2–3/Options, R3 Options 2–3, R4 Phases 4–5 |

---

## 13. New roadmap — cleanup features, startup update check, and discovery fixes

Status: **in progress** (December 2026). This section adds the disk/app-cleanup
work derived from a review of BleachBit, plus two reported defects. It does
not replace the phases above; it extends the existing architecture.
Fixes F-1 (§13.8) and F-2 (§13.9) are **implemented and tested**; phase 0
(§13.3), the APT half of phase 1 (§13.4), phase 2 (§13.5) and phase 3
(§13.6) are **implemented and tested**; the follow-up batch (§13.11) —
failure-message curation, multi-launcher rows, auto-clean after
uninstall, the single **Clean up…** chooser and the **Updates** column —
is **implemented and tested**; Snap disabled revisions shipped as the
`remove-snap-revision` helper action (N-10, §13.4), and the rest of
phase 4 (journald vacuuming, rotated-log cleanup) stays deliberately
deferred until a concrete need appears (§13.7), in the order given in
§13.10.

### 13.1 Scope and sources

Reviewed upstream behaviour, not code: BleachBit's Linux cleaners
(`cleaners/apt.xml`, `cleaners/snap.xml`, `cleaners/journald.xml`,
`cleaners/thumbnails.xml`, `cleaners/deepscan.xml`), its system cleaner and
whitelist logic (`bleachbit/Cleaner.py`), Unix trash/log helpers
(`bleachbit/Unix.py`), and deletion primitives (`bleachbit/FileUtilities.py`,
`bleachbit/DeepScan.py`). BleachBit is GPL-3.0-or-later; Appector must
reimplement equivalent behaviour independently and never copy its code.

Security advisories reviewed and applied as design constraints:

- [GHSA-hgg9-gwwr-5q28](https://github.com/bleachbit/bleachbit/security/advisories/GHSA-hgg9-gwwr-5q28)
  — symlink race lets root delete outside selected directories; fixed in
  BleachBit 6.0.7.
- [GHSA-q5ww-c3j6-8j23](https://github.com/bleachbit/bleachbit/security/advisories/GHSA-q5ww-c3j6-8j23)
  — user-writable cleaner definitions can execute commands; never load
  cleaner rules or scripts from user-controlled paths.
- [GHSA-vcjw-px28-5w94](https://github.com/bleachbit/bleachbit/security/advisories/GHSA-vcjw-px28-5w94)
  (CVE-2026-55567) and
  [GHSA-xmf4-gr6g-h3w5](https://github.com/bleachbit/bleachbit/security/advisories/GHSA-xmf4-gr6g-h3w5)
  — privileged deletion TOCTOU/junction races; reinforce root-side identity
  revalidation and descriptor-anchored operations.

Functional lessons from upstream issues:

- Delete directory *contents*, never directory roots: [#2123](https://github.com/bleachbit/bleachbit/issues/2123).
- Fresh IPC/nonce files must not be deleted: [#2226](https://github.com/bleachbit/bleachbit/issues/2226),
  age-filter requests [#1956](https://github.com/bleachbit/bleachbit/issues/1956),
  [#1957](https://github.com/bleachbit/bleachbit/issues/1957),
  [#1958](https://github.com/bleachbit/bleachbit/issues/1958).
- Overlapping cleaners must not double-target data:
  [#1798](https://github.com/bleachbit/bleachbit/issues/1798).
- Keep-lists must prune traversal, not only hide results:
  [#2610](https://github.com/bleachbit/bleachbit/issues/2610).
- Broad development-pattern cleaning destroys working environments:
  [#2321](https://github.com/bleachbit/bleachbit/issues/2321).
- Browser-profile rules are brittle:
  [#2261](https://github.com/bleachbit/bleachbit/issues/2261),
  [#2628](https://github.com/bleachbit/bleachbit/issues/2628).
- App-data cleanup after uninstall is a real gap:
  [#1972](https://github.com/bleachbit/bleachbit/issues/1972);
  Snap disabled revisions [#1052](https://github.com/bleachbit/bleachbit/issues/1052);
  Flatpak unused runtimes [#1416](https://github.com/bleachbit/bleachbit/issues/1416)/
  [#1055](https://github.com/bleachbit/bleachbit/issues/1055).

### 13.2 Current coverage vs. missing features

| Capability | BleachBit reference | Appector today | Target |
|---|---|---|---|
| APT autoremove | `cleaners/apt.xml` | **Covered** — preview, simulation, plan binding, helper | Keep |
| APT `clean` / `autoclean` / list cleanup | `cleaners/apt.xml` | **Covered** — preview, simulation, plan binding, helper | Keep |
| APT residual configurations | package cruft issues [#1130](https://github.com/bleachbit/bleachbit/issues/1130) | **Covered** — stronger than upstream: backup/restore/undo | Keep |
| Flatpak unused runtimes | [#1416](https://github.com/bleachbit/bleachbit/issues/1416) | **Covered** | Keep |
| Snap disabled revisions | `cleaners/snap.xml`, [#1052](https://github.com/bleachbit/bleachbit/issues/1052) | **Covered** — snapd's own `snap remove --revision`, root-side re-check (N-10) | Keep |
| General trash cleanup | `bleachbit/Cleaner.py`, `Unix.py` | **Covered** — in-process, age threshold and keep list | Keep |
| `/tmp` and `/var/tmp` | System cleaner | **Covered** — the invoking user's own stale files only | Keep |
| Thumbnails / XDG caches | `cleaners/thumbnails.xml` | **Covered** | Keep |
| Recent documents / broken `.desktop` | System cleaner | **Missing** — optional low-risk items | Deferred |
| Journald / rotated logs | `cleaners/journald.xml`, `Unix.py` | **Missing** | Phase 4 (later) |
| App data after uninstall | [#1972](https://github.com/bleachbit/bleachbit/issues/1972) | **Covered** — user scope, exact-identity evidence, re-verify before delete; opt-in auto-clean right after uninstall | Keep; system scope → Phase 4 |
| Localizations | `cleaners/localizations.xml` | **Missing** | Deferred |
| Deep-scan patterns / custom folders | `cleaners/deepscan.xml` | **Missing** | **Avoid** — too risky |
| Free-space wipe / memory / clipboard | System options | **Missing** | **Out of scope** |

### 13.3 Phase 0 — shared safe-cleanup foundation (hard prerequisite)

**Status: implemented** (December 2026), as `appector/cleanup_rules.py`
(the static catalogue, with a `validate_catalogue()` structural check) and
`appector/cleanup.py` (`resolve_roots`, `preview_walk`, `delete_walk`,
the keep list, `apply_overrides`, `build_plan`/`verify_plan`). The walk
opens the root once with `O_DIRECTORY|O_NOFOLLOW`, pins its device/inode,
re-opens every child and compares identities before descending, refuses
another device, ignores symlinks, unlinks only relative to a verified
parent descriptor, keeps the roots themselves, and stops at the rule's
file/byte caps — a capped preview never reaches the destructive pass.
Plan binding lives in `plans.check_cleanup_plan`: the root side
re-measures and refuses any growth. The keep list applies to
**user-scoped** rules only, because system rules reach the helper and the
helper accepts a rule id, never a path. Tests: `tests/test_cleanup.py`.

No user-facing cleaner ships before this phase.

1. **Built-in, read-only cleaner catalogue.** Each rule declares scope
   (user/system), allowed roots, file types, recursion depth, age cutoff,
   exclusions, and size/count caps. No user-supplied rule files, no custom
   commands, no CleanerML-like loading (GHSA-q5ww lesson).
2. **Separate user and system scopes.**
   - User-scoped cleanup runs directly as the invoking user, without pkexec.
   - Only operations that genuinely need root become helper actions. Those
     actions accept a rule ID and validated parameters, never arbitrary
     paths from the GUI.
3. **One descriptor-anchored deletion module.** Pin each starting directory,
   verify device/inode identity, walk with `openat`/`O_NOFOLLOW`, refuse
   mount crossing, and unlink relative to the verified parent. Open-file
   detection is best-effort, not a security boundary.
4. **Safety defaults:** preserve root directories, skip recent files, skip
   open files where detectable, skip unexpected file types, abort on identity
   change, and enforce file-count/byte caps.
5. **Persistent keep list** with clear precedence, evaluated *before*
   traversal so ignored trees are never walked.
6. **Plan binding.** Preview counts/bytes, then execute the same rule ID,
   roots, age cutoffs and exclusions the user reviewed. Helper actions
   recompute candidates root-side.
7. **Deduplicate targets** so thumbnails, caches or app directories cannot
   be deleted twice by overlapping rules.

Integration points: new `appector/cleanup_rules.py` (static catalogue) and
`appector/cleanup.py` (preview/plan/execution primitives); extend
`appector/plans.py` with a cleanup plan type or a rule-bound plan payload;
extend `appector/settings.py` for keep-list and age-threshold settings;
add `appector/ui/controllers/cleanup.py` for the workflow.

### 13.4 Phase 1 — package-manager cleanup

**Status: implemented** (December 2026). APT shipped as the `clean-apt`
helper action plus its polkit action, `helper_client.clean_apt()`, and
**Tools → Clean package cache…**
in the main menu (chooser → measured preview → confirm → progress →
result). The three APT rules are catalogue entries (`apt-cache`,
`apt-autoclean`, `apt-lists`): the first two run their fixed argv through
the helper, the lists rule walks `/var/lib/apt/lists` with the phase-0
walker while holding APT's locks and refusing when a transaction is
running. Autoclean's preview parses `apt-cache policy` and counts only
cached versions no source offers, falling back to the full cache size
when apt cannot answer. Tests: `tests/test_cleanup.py` (validation,
handler, measurement) plus the packaging parity tests.

Snap disabled revisions shipped as §14 **N-10**: `snap remove <name>
--revision <n>` is snapd's own supported command for deleting one
superseded revision, so the flow offers exactly that — revision IDs and
payload sizes first, a plan-bound confirmation, and a root-side re-list
of the live disabled set before anything runs (a revision that became
active since the preview refuses the whole request). Hand-deleting
`.snap` files plus snapd's state remains exactly the kind of
unvalidated root deletion this roadmap refuses to build.

Implement through package-manager commands and the existing helper, not
filesystem walks.

- **APT cache cleanup:** `apt-get clean` and `apt-get autoclean`, with
  preview and disk-space reporting.
- **APT list cleanup:** optional, separately confirmed action for root-owned
  files under `/var/lib/apt/lists`, preserving `lock` and `partial`; warn
  that `apt update` is required afterwards and refuse while APT is locked.
- **Snap disabled revisions:** remove old disabled revisions using Snap
  commands, showing revision IDs first.
- **Keep existing Flatpak unused-runtime and APT autoremove flows unchanged.**
- Refuse concurrent package cleanup while another APT/dpkg transaction is
  active; verify command exit status and report partial failure accurately.

Do **not** automatically remove heuristic “unavailable/orphaned” packages;
report them only.

### 13.5 Phase 2 — user-scoped trash, temp, and caches

**Status: implemented** (December 2026), as user-scoped catalogue rules
(`user-trash`, `user-tmp`, `thumbnails`) run in-process from the
**Tools → Clean up…** chooser (the user-cleanup rules) — no helper and
no polkit, because the walk only ever
touches the invoking user's files. Settings… → Cleanup adds
`cleanup_min_age_hours` (an age threshold that can only tighten a rule's
own cutoff) and `cleanup_keep_paths` (absolute paths the user rules must
preserve; system rules never see it). The confirm dialog repeats the keep
list, a capped preview refuses instead of half-deleting, and deletion
goes through the phase-0 walker (owner/age/kind filters, identity
re-check, roots preserved). Tests: `tests/test_maintenance_controller.py`
(`UserCleanupFlowTests`) and `tests/test_settings.py`. Not shipped from
the original list below: targeted `~/.cache` sub-cleans and the optional
broken-`.desktop`/recent-document items — no concrete need appeared, so
they stay deferred rather than half-built.

- **Trash cleaner:** home trash first; per-mount and Snap trash only with
  explicit ownership and same-device checks. Support an age threshold and
  delete only trash contents.
- **`/tmp` and `/var/tmp`:** fixed roots only; delete only files owned by
  the invoking user, on the same device, older than a minimum age, and not
  open. Never delete directories, sockets, or root-owned files; preserve
  `/tmp/.X11-unix` and similar IPC areas.
- **Thumbnails:** separate rule for `$XDG_CACHE_HOME/thumbnails` and legacy
  locations so it is not silently included in another cache rule.
- **Targeted caches:** start with known-safe regenerable caches rather than
  deleting all of `~/.cache`.
- **Optional low-risk items:** broken user `.desktop` files and
  recent-document entries; parse defensively and never touch a dangling
  symlink's target.

### 13.6 Phase 3 — application remnants after uninstall

**Status: implemented** (December 2026), user scope only: everything runs
in-process against the invoking user's own folders — no helper, no polkit,
no root. Shipped from the **Tools → Clean up… → App leftovers…**
chooser entry (`win.clean-app-leftovers`, action handler
`on_app_leftovers_clicked`,
core in `appector/app_leftovers.py`, picker in
`appector/ui/leftover_selection.py`). Tests: `tests/test_app_leftovers.py`
(evidence rules, measurement, capped/kept folders, re-verify, prune) and
`AppLeftoverFlowTests` in `tests/test_maintenance_controller.py`.

**Auto-clean after uninstall (opt-in):** `Settings… → Cleanup →
Auto-remove leftovers on uninstall` (`auto_clean_leftovers`, default
off) runs `app_leftovers.clean_after_removal(manager, package_id, …)`
right after a successful APT/Flatpak/Snap removal — same evidence rules
(keep list and minimum age first, registry re-check before deleting,
user scope only), results appended to the removal dialog. Hooked in
`removal.on_batch_finished` (batch) and `details_window.on_removal_finished`
(single). Tests: `CleanAfterRemovalTests` in
`tests/test_app_leftovers.py`.

Addresses [#1972](https://github.com/bleachbit/bleachbit/issues/1972) without
becoming a heuristic file shredder.

- Candidates derive from **exact application identity**, never from names a
  repository merely knows:
  - Debian/Ubuntu: the folder's exact name equals a package that dpkg's
    *status* database records as **removed** (`rc`/`rn` — never `un`, which
    is the never-installed state), and no installed package owns the name
    in either `-` direction (a `libreoffice` folder next to an installed
    `libreoffice-core` is refused). Multiarch collapses to one base name.
  - Flatpak: `~/.var/app/<app-id>` with no registration in
    `flatpak list --app` (no `flatpak` binary ⇒ every folder, since flatpak
    alone creates that tree).
  - Snap: `~/snap/<name>` with no registration in `snap list`.
  - **Evidence rejected on purpose:** APT-repository-known package names
    (that rule offered the *live* data of a running `zeitgeist` daemon and
    of a three-days-old `libreoffice` folder on the development machine)
    and dpkg's `available` database (`un` entries).
- Offered only **after confirmation**, never automatically. The Settings
  keep list and minimum age apply *before* anything is offered; a folder
  over the safety cap (50 000 files) is refused with a warning instead of
  being half-promised; a scan lists at most 100 folders and says how many
  were left out.
- The dialog shows each folder's kind, exact path, file count and measured
  size, with a live "space to be freed" row; nothing can be confirmed with
  an empty selection.
- Re-verified **right before deletion** (the confirm dialog can sit open
  while the system changes): an app that came back, a registry that can no
  longer be read, or a folder swapped for a symlink ⇒ skipped with a
  warning — failing closed is the only safe direction.
- Deletion uses the phase-0 walker (mount-safe, never follows links, keep
  list honoured), then removes the **emptied folder root** itself, including
  links and empty folders inside it. That is the documented deviation from
  "roots are never removed": a leftover's root belongs to an application
  that is gone (BleachBit #2123's concern does not apply to it).

Documented gaps (accepted for v1, recorded here so they are not rediscovered):

- **Purge history is not parsed:** whether dpkg keeps an entry after
  `apt purge` is unresolved, and `/var/log/apt/history.log` is not read, so
  a fully purged package can be a false negative (its folder simply is not
  offered).
- **System scope deferred:** `/var/lib/flatpak/app`, `/var/snap` and other
  users' folders would need a root helper action — see §13.7.
- **AppImage and manual installs have no registry**, so nothing can be
  proven about their folders; deliberately not offered.
- A still-running process of a removed package is not detected; on Linux
  the deletion would only unlink its open files.
- The confirm dialog does not yet hand off to the existing backup/archive
  path for Flatpak/Snap app data (follow-up, not blocking).
- Browser-profile and developer-directory cleaners stay deferred, and no
  generic patterns (`venv`, `node_modules`, `__pycache__`, `*.bak`) become
  default cleaners.

### 13.7 Phase 4 — optional / deliberately excluded

- **Later, system-scope only:** leftovers of uninstalled apps outside the
  invoking user's home (`/var/lib/flatpak/app`, `/var/snap`, other users)
  as narrow root-helper actions (shipped as N-9 in §14); journald
  vacuuming and rotated-log
  cleanup as
  narrow helper actions with configurable retention, open-log checks, and
  descriptor-anchored deletion of only conservatively recognised rotated
  files.
- **Low priority:** localization cleanup.
- **Do not build:** free-space overwriting, clipboard/memory wiping,
  arbitrary custom-folder deletion, deep-scan pattern cleaners,
  browser-profile-specific cleaners, or executable cleaner rules.

### 13.8 Fix F-1 — automatic update check at startup

**Status: implemented** (December 2026). Shipped as: `DEFAULTS` now carries
`auto_check_app_updates`/`auto_check_self_updates` = **True** with
`*_set` companion keys recording an explicit user choice (a legacy
opt-in-default file migrates to on once, a recorded opt-out survives);
`schedule()` and the self-update arm use `FIRST_CHECK_DELAY_SECONDS` +
`FIRST_CHECK_JITTER_SECONDS` (10–15 s) when a check has never run, and keep
settle+jitter afterwards; `MainWindow.show_update_notice()` replaces the old
opt-in prompt with an informational `OK` dialog that changes no setting; the
README section and §9.1 above were rewritten to match. Tests:
`tests/test_settings.py` (defaults, migration, explicit opt-out, notice),
`tests/test_auto_updates.py` (first-ever delay, explicit opt-out, isolation).

**Reported behaviour:** Appector does not check for updates when it starts;
the user must open the menu and run a check before updates appear.

**Current cause (verified in code):**

- `appector/settings.py` defaults `auto_check_app_updates` and
  `auto_check_self_updates` to **False**.
- `appector/ui/controllers/auto_updates.py::schedule()` returns immediately
  when the toggle is off, so no timer is ever armed.
- `appector/window.py::check_update_opt_in()` shows a one-time prompt whose
  default response is “Not now”; declining leaves both toggles off.
- Even when enabled, `schedule()` adds `SETTLE_SECONDS + JITTER_SECONDS`
  (up to ~5.5 minutes) after the first scan, so the first check is not
  immediate.

**Required behaviour:**

1. Installed-app background checks become **on by default** for new and
   existing installs; self-update checks follow the same policy (both remain
   read-only checks — nothing is downloaded or installed without
   confirmation).
2. After the first successful scan, if a check is due (never checked, or the
   interval has elapsed), run it shortly after startup instead of waiting
   out the full jitter. Keep the interval, metered-link, budget, and
   in-flight guards.
3. Replace the opt-in prompt with a one-time informational notice explaining
   that Appector checks for updates in the background and that Settings…
   can disable it. Existing installs migrate to the new default unless an
   explicit opt-out is recorded; if preserving a prior “Not now” matters,
   add an explicit opt-out key before shipping.
4. Update README §“Background update checks (opt-in)” and roadmap §9.1 to
   reflect default-on; auto-*install* stays off.
5. Manual menu checks continue to work and remain the way to force an
   immediate fresh check.

**Acceptance tests:**

- Fresh settings → first scan completes → update check runs without opening
  the menu; banner/toast appears if updates exist.
- Existing settings migration enables checks unless an explicit opt-out is
  present.
- Check runs at most once per interval; a second launch inside the interval
  does not duplicate work.
- Metered link, busy flow gate, offline, and partial-source failures behave
  as today (no auth prompt, no silent install).
- Self-update and app-update timers do not block each other; destroying the
  window cancels pending timers.

### 13.9 Fix F-2 — .deb-installed apps missing from the list (SoftMaker FreeOffice)

**Status: implemented** (December 2026). `scan_apt()` now sorts every owned
desktop file (package-stem match first, then alphabetical), parses them in
order, and accepts the first visible entry with a non-empty name —
continuing to a named entry without `Exec` only when no candidate launched.
A package is marked seen only once an entry is accepted; when every owned
file is unusable a warning lists the candidates (hidden-only packages stay
quiet, since `NoDisplay` helpers are normal). Regression tests:
`tests/test_regressions.py::F2DebDiscoveryTests` (six-file FreeOffice
fixture, plus an only-broken-files case). Live check on a machine with
SoftMaker installed first listed `FreeOffice 2024 PlanMaker`; the
follow-up batch (§13.11) then widened this to **one row per usable
launcher** — `FreeOffice 2024 Planmaker`, `FreeOffice 2024 Textmaker`
and `FreeOffice 2024 Presentations` from the same package — with
same-key mark sync and `get_marked_entries` dedup so the package is
still marked and removed once.

**Reported behaviour:** a locally installed `.deb` (example:
`softmaker-freeoffice-2024`, status `ii`, version `3714`) does not appear in
Appector's app list.

**Verified root cause:**

- `scan_apt()` correctly finds the package and its six owned desktop files:
  `textmaker-free24.desktop`, `planmaker-free24.desktop`,
  `presentations-free24.desktop`, `textmaker-2024.desktop`,
  `planmaker-2024.desktop`, `presentations-2024.desktop`.
- When a package owns several desktop files and none matches the package
  name, `scan_apt()` picks `names[0]` (alphabetically first:
  `planmaker-2024.desktop`) and parses **only that one**.
- `planmaker-2024.desktop` has no `[Desktop Entry]` header, so
  `parse_desktop_file()` returns an empty name; the code then `continue`s and
  the package is skipped entirely. It never falls back to the valid
  `*-free24.desktop` entries, which parse correctly with name, category and
  executable.
- The `seen_packages` bookkeeping also risks marking a package seen for an
  invalid candidate in variants of this code path.

**Required fix:**

1. In `scan_apt()`, parse **all** desktop files owned by a package.
2. Choose the first entry that is visible, has a non-empty name, and has a
   usable `Exec`/`TryExec`; prefer an entry whose stem matches the package
   name, then any valid visible entry.
3. Never mark a package seen until a valid entry has been accepted; if no
   owned entry is valid, report the package in diagnostics rather than
   silently dropping it (and consider a metadata-only fallback row).
4. Salvage malformed-but-parseable entries where safe: a missing
   `[Desktop Entry]` header should not hide a package when another owned
   entry is valid; if only malformed entries exist, show a warning instead of
   an invisible app.
5. Keep multiarch `name:arch` identities, source detection, install-date
   lookup, and the existing deduplication rules.

**Acceptance tests (fixture-based, no live system dependency):**

- One package owns six desktop files; two are valid (`*-free24`), several
  lack the header or leading whitespace — package appears with a valid
  name/exec (since §13.11: one row per usable launcher, three for
  FreeOffice).
- Package-name-matching entry preferred when multiple valid entries exist.
- Package with only invalid/unowned entries is reported as a diagnostic, not
  silently omitted.
- Existing single-entry, multi-app, multiarch, and `NoDisplay`/`Hidden`
  cases continue to pass.
- Regression test named for SoftMaker FreeOffice so the real-world case stays
  covered.

### 13.10 Sequencing and definition of done

1. ~~**Fix F-2 first**~~ **done** (scanner correctness; small, testable, no
   security surface).
2. ~~**Fix F-1 second**~~ **done** (settings/scheduler/product-policy change;
   README and tests updated).
3. ~~**Phase 0 cleanup foundation**~~ **done** — walker, catalogue, keep list,
   plan binding, tests.
4. **Phase 1**: APT `clean`/`autoclean`/lists **done**; Snap disabled
   revisions **done** (N-10 — snapd's own `snap remove --revision`).
   **Phase 2 user
   trash/temp/caches done** — in-process walker, Settings age threshold
   and keep list. **Phase 3 app leftovers done** — exact-identity
   detection (§13.6), re-verify before delete, emptied roots removed;
   auto-clean after uninstall done (§13.6/§13.11); system-scope leftovers
   stay deferred with phase 4.
5. **Follow-up batch done** (§13.11): failure-message curation,
   multi-launcher rows, auto-clean setting, single **Clean up…** chooser,
   **Updates** column.
6. Phase 4 items remain deferred unless a concrete need appears.

Done means: FreeOffice-class `.deb` apps are listed; a normal startup checks
for updates automatically without menu interaction; cleanup features use the
Phase 0 safety model; every new feature has the tests listed above; README
and this roadmap agree with the shipped defaults; no code or rules are
copied from GPL BleachBit.

### 13.11 Follow-up batch — bug screenshots and UI polish

**Status: implemented and tested** (December 2026), independent
commits, each with its tests:

1. **Failure-message curation** (bug screenshots): a helper reply of
   `Rejected: Unknown action: '<action>'.` is rewritten into upgrade
   advice ("the installed helper predates this action — reinstall the
   helper package"), and `Err:N` APT refresh failures fold up to two
   indented reason lines under the error instead of showing a bare
   `Err:8`; a failed lists refresh appends the guidance that the
   on-disk lists were kept. Any action benefits — the curation happens
   where a result event becomes a `HelperResult`.
2. **Multi-launcher rows** (§13.9 follow-up): one row per usable
   desktop file per package; incremental merge keys on
   `(key, details, exec_name)`; `get_marked_entries` dedups by key for
   APT/Flatpak/Snap (Manual/AppImage stay distinct); a check toggle
   syncs every row sharing the key.
3. **Auto-clean after uninstall** (§13.6): `auto_clean_leftovers`
   setting + Settings switch + `clean_after_removal()`, hooked into the
   single and batch removal completion paths.
4. **One Clean up… chooser**: the three menu entries ("Cleanup &
   residuals…" in the main menu, "Clean up files…" and "Clean up app
   leftovers…" in Tools) collapse into a single **Tools → Clean up…**
   item whose chooser also offers **App leftovers…** and **Residual
   configurations…**; both flows are unchanged behind their new entry
   point (`win.cleanup-residuals` stays as a keyboard shortcut/action,
   relabelled "Residual configurations"). The chooser itself is an
   `Adw.Dialog` — 560 px content width, a header bar carrying
   libadwaita's close control, Cancel owning the initial focus so a
   reflexive Enter never starts a cleaner. Stacked as
   `Adw.AlertDialog` responses it rendered 300×710: a narrow tower of
   nine buttons with no close button at all.
5. **Updates column**: a dedicated **Updates** column between Version
   and Installed shows "Update available"/"—" and sorts by the flag;
   the Name-column badge is gone (grid badge kept). While wiring the
   cell: the GObject notify detail must be the canonical dash form
   (`notify::has-update`) — `notify::has_update` matches nothing, which
   is why the old badge and the grid card badge never updated live.
6. **Review follow-ups**: cleanup preferences (`cleanup_min_age_hours`,
   `cleanup_keep_paths`, `auto_clean_leftovers`) join `RESTOREABLE` —
   a backup/restore no longer silently reverts them — and a restore
   now filters through `settings.valid_restore()` (known keys, values
   that pass their validator: a backup is untrusted input, while
   `settings.update()` trusts its caller); the auto-clean policy
   deduplicates into `app_leftovers.auto_clean_after()`, shared by the
   batch and details completion paths, each of which only formats the
   outcome; `RemovalController` defines `_batch_cancel` from
   construction so a completion handler can always read it; ruff runs
   clean again (an unused sorter expression in the Updates column).

**Tests:** new cases in `tests/test_maintenance_controller.py` (the
chooser's dialog shape: width, one close control, initial focus,
dispatch), `tests/test_regressions.py`, `tests/test_app_leftovers.py`
(`CleanAfterRemovalTests`, `AutoCleanAfterTests`),
`tests/test_auto_updates.py` (`UpdateBadgeTests`), menu-label
expectations and the batch auto-clean wiring in
`tests/test_ui_lifecycle.py`, the Settings switch in
`tests/test_settings.py` and restore filtering in `tests/test_backup.py`.

---

## 14. Next backlog — post-§13.11, recommended implementation order

**Status: in progress** (December 2026). Twelve candidates from the
post-§13.11 brainstorm, sequenced by effort/impact. N-1 (persisted
column layout), N-5's read-only verbs, N-6 (storage-health Tools page),
N-7 (install by drop, MIME and CLI) and the day-sized polish N-2…N-4
have shipped — waves 1–4 and the between-waves polish are done — and
N-8 (the post-removal report) and N-9 (Phase 4 system-scope leftovers)
have shipped from the need-driven tail, as have N-10 (disabled Snap
revisions), N-11 (the disk-usage treemap) and N-12 (the changelog
pane behind each update flag); the §14 list is now fully shipped.
Every item keeps
the Phase 0 safety model (root helper, per-action polkit, plan binding,
no root GUI; user-scope work in-process) and learns from BleachBit
without copying GPL code.

### Wave 1 — N-1 Persist the column layout (days)

The window remembers its size, view mode and search… but not the table
the user actually arranged. `ui.json` gains two keys and the header
gains a column chooser.

* **Widths:** `Gtk.ColumnViewColumn.get_fixed_width()` returns `-1`
  until something sets it — a user drag is exactly the moment the value
  becomes real. Save `columns: {key: {"width": int}}` only for widths
  `>= 0`; `-1` columns keep content sizing on restore (the reason the
  old `ui_state.py` gave up on widths: `get_width()` does not exist in
  GTK 4, and blanket-restoring `set_fixed_width` froze content-sized
  columns — neither problem applies to the `-1` sentinel). The
  existing `notify::fixed-width` → `MIN_COLUMN_WIDTH` guard keeps
  honoured on restore.
* **Visibility:** a **Columns** popover next to the table/grid toggle
  (`Gtk.MenuButton`, `view-column-symbolic`) listing every entry of
  `window.column_widgets` as a check button with its column title
  ("Marked", "Name", "Origin", "Type", "Version", "Updates",
  "Installed"). Saved as `columns: {key: {"visible": bool}}`; the last
  visible column can never be unchecked. Every toggle runs
  `columns.sync_last_column_expand()` and `window.save_ui_state()`
  immediately (the view-mode button precedent).
* **Sort:** read back through `Gtk.ColumnViewSorter`
  (`get_primary_sort_column()` / `get_primary_sort_order()`), saved as
  `sort: {column: key|None, "order": "ascending"|"descending"}`,
  restored with `column_view.sort_by_column(...)`. Restore runs *after*
  the default "Name ascending" is applied so a saved sort wins; an
  unknown key or an unreadable shape is dropped, never fatal.
* **Tests:** a second window over the same `XDG_STATE_HOME` must come
  back with the arranged table (width, hidden column, sort column and
  direction round trip); the chooser refuses to hide the last visible
  column; unknown saved keys are ignored; the popover lists exactly
  the built columns.

### Wave 2 — N-5 CLI / headless mode (weeks)

**Read-only verbs shipped** — `appector list | updates | leftovers`,
each with `--json`. Subcommands rather than the flags sketched here:
each verb owns its options (`--keep`, `--min-age-hours`) and its own
`--help`, and a leading verb dispatches in `main.py` before the GUI
parser sees it, so `appector file.deb` is untouched. The CLI talks to
`scanners`/`actions`/`app_leftovers` directly and must not import
`appector.ui` (a subprocess test pins the whole chain free of `gi`).
Exit codes are the contract: `0` success, `1` failure or an incomplete
answer, `2` usage error, `100` = updates available (dnf convention);
JSON on stdout, diagnostics on stderr. One source bug surfaced while
building it: python-apt's `Cache()` prints apt progress on stdout at C
level — `Cache(None)` silences it, which also stops the noise in the
GUI's terminal.

Still to come: removal verbs behind the same preview → plan → helper
chain (pkexec works headless) — never a `--force` bypass of the plan
binding.

### Wave 3 — N-6 "Storage health" dashboard (weeks)

**Shipped as a Tools page** — `Tools → Storage health…` opens a third
`main_stack` page (chosen over a dialog off `Clean up…`): one pass of
read-only aggregation over sources the project already owns, each row
entering the *existing* flows, no new removal paths.

* **Policy layer** (`storage_health.collect()`, pure data): biggest
  apps by size — one `dpkg-query` batch for APT (`Installed-Size`),
  `flatpak info --show-size` per install, Snap's `.snap` payload
  files stat'ed directly (no snapd round-trip; the file size is what
  a removal would reclaim), recorded paths for AppImage/Manual;
  leftover folders through `find_leftovers()` with the live keep list
  and minimum age; unused Flatpak runtimes from the declined
  `uninstall --unused` preview, refs parsed by the shared
  `find_unused_refs()`; disabled Snap revisions from `snap list
  --all`, one row per snap — since N-10 the row opens the removal
  flow; duplicate groups merged across both sides
  of each collision; the simulated `apt autoremove` set with its
  freed-space figure. Rows are capped per section (`limit`) while
  summaries count the full set. Every section fails independently — a
  missing tool or failed command becomes its own `unavailable`/
  `error` block, and `collect()` catches anything unexpected, so one
  broken source never blanks the page.
* **Page** (`StorageHealthPageController`): back / title / re-check
  top bar over the sections; measurement runs off-thread through
  `run_async` and every open re-collects — a dashboard, not a cache.
  Rows route only into flows that exist: the details window in place;
  leftovers, Flatpak cleanup and autoremove close the page first and
  open their dialogs over the list they came from; duplicates flips
  the sidebar filter; Snap revisions are informational (no chevron).
  The empty-state update stands down while the page owns the stack
  and corrects the list the moment it closes.
* **CSS find:** GTK4's built-in Adwaita defines no `.error` rule, so
  the class already applied by the update and maintenance error
  labels was a silent no-op rendering white — now defined once
  application-wide (`#e01b24`), all three surfaces read as failures.
* **Tests:** 22 pure aggregation tests (each source stubbed, the
  ranking/parse/grouping logic run for real, plus the `collect`
  contract: page order, a broken source yields an error section not a
  missing one, settings defaults) and 10 GUI tests through the real
  window (menu action opens and re-collects, loading precedes the
  render, every state renders as designed, every row lands in its
  flow, the guard pins stay-while-open/correct-on-leave). Verified
  live against a full scan (4.9 GB ranked across 68 apps; every other
  section correctly empty on a clean machine) and by offscreen GSK
  snapshots of all six section states.

### Wave 4 — N-7 Install by double-click / drag-drop (weeks)

**Shipped** — Appector is something a file manager can hand packages
to, on every entry point: drop on the window, the installer dialog, a
desktop MIME association / double-click (`HANDLES_OPEN` → `do_open` →
the install dialog), and a headless `appector install <path>` verb.
The `.deb` path keeps its staging + hash + plan binding in `helper.py`
throughout; no new install path bypasses review.

* **`.flatpak` bundles** (the roadmap's format gap): the classifier
  only knew `.flatpakref`, so an offline bundle was "unsupported".
  New `install_flatpak_bundle(_batch)` runs `flatpak install -y --
  <abs path>` through the shared gated builder — the `--` terminator,
  the pkexec system-scope wrap and the S3 plain-HTTP refusal come
  along for free — with exit code as verdict (F-08: an already
  installed bundle is "Nothing to do", a success) and the source
  trashed only after success. Classification moved to a gi-free
  `install_paths.py` shared by the dialog controller and the CLI.
  Bundles carry their own consent dialog (offline installer; trust
  your publisher), then ride the existing batch — including through
  the deb-review continuation.
* **`appector install FILE…`** (the N-5 remainder): without `--yes`
  it is a pure preview — every file listed with its size, the `.deb`
  path run through the real staged review + APT simulation, staging
  swept away — exiting `100`, the dnf convention now shared with
  `updates`. With `--yes` the flag *is* the consent: each bucket
  installs through its batch manager, one failure fails the command
  without dropping the rest. Exit `2` gained "unsupported file type"
  alongside argparse usage errors; the no-root invariant and
  per-bucket JSON output hold.
* **Packaging**: the desktop file's `MimeType` gains
  `application/vnd.flatpak`; chooser filters, dialog labels, README
  and the man page's new COMMANDS section say `.flatpak`.
* **Tests:** 7 manager + 5 GUI + 7 CLI tests (preview mutates
  nothing, consent precedes the batch, every bucket reaches its
  manager with the right scope, a failure doesn't stop the rest, the
  no-gi import proof covers the new modules); 1236 total green.

### Between waves — day-sized polish

* **N-2 Chooser type-ahead (shipped):** a `Gtk.SearchEntry` atop the
  §13.11 chooser filters its rows by title *and* summary as you type
  (immediately on `changed`, not SearchEntry's delayed signal); an
  emptied section hides with its heading, a "No options match" line
  appears only while a query matches nothing, and Escape clears a
  typed filter first — only an empty one falls through to close the
  dialog.
* **N-3 Update-all + off-thread auto-clean (shipped):** the update
  results dialog's primary button reads "Update all (N)" while every
  row is checked (they all start that way) and "Update selected (N)"
  for a partial pass, with Select all / Select none toggles making
  one-click "all" reachable again; `auto_clean_after` moved off the
  main loop on both removal paths — the batch runs the policy in its
  worker and passes formatted lines to the completion handler, the
  details card hands it to `run_async` and reloads/closes only in the
  outcome callback (a failed pass still finishes the card).
* **N-4 Shortcuts-label test (shipped):** one table-driven test
  asserting the `SHORTCUT_GROUPS` labels still match the menu and
  chooser vocabulary, in both directions — labels can never drift
  again (the "Cleanup and residuals" case).

### Later — bigger bets (need-driven)

* **N-8 Post-removal report (shipped):** after a batch, one private
  report per user (state dir `removal-reports/`, `0600`, newest ten
  kept) answers what a confirmation cannot: *Removed applications*,
  *Protected by your keep list*, and *Residual configuration left in
  place* — each section pointing at the flow that can still clean it
  (Clean up… → App leftovers / Residual configurations, `appector
  leftovers`, or the Settings keep-list row). The candidate rules were
  extracted into a shared `removal_candidates()` (auto-clean and the
  report now read the same code), the gather runs on the batch's
  worker thread, and a report that cannot be written costs a log line
  — never a failed removal. A full success shows the path in the
  "Removal finished" message; a partial or failed run leaves it in the
  still-open dialog.
* **N-9 Phase 4 system-scope leftovers (shipped):** the last piece of
  the cleanup story (§13.7 deferral) — folders uninstalled apps left
  outside the invoking user's home (`/var/lib/flatpak/app`, `/var/snap`,
  other users' XDG folders) behind a new "System leftovers
  (administrator)" chooser row. Two narrow helper actions carry it,
  `list-leftovers-system` (read-only, root-side re-measure — other
  users' homes are unreadable from the GUI) and `clean-leftovers-system`
  (delete), each with its own polkit action. The catalogue shape
  (`is_candidate_path`: a direct child of a known parent, normalised,
  safe name component) is the only allow-list a request can carry, the
  helper re-runs the shared scan before deleting, and the plan binds
  both the exact path set and the previewed amounts — a folder the
  preview would not offer, or one that grew since the confirm, refuses
  before a single file goes. The invoking user's own home is skipped
  (the user-scope scan owns it) and the keep list stays client-side.
* **N-10 Snap disabled revisions (shipped):** cleanup for what N-6 now
  lists — a `snap-disabled` row per snap opens the flow, which
  re-lists the disabled set live, shows the revision IDs and payload
  sizes first, and deletes through the new `remove-snap-revision`
  helper action (own polkit action, plan-bound to the exact
  `name:revision` set, root-side re-check that every pair is still
  disabled before snapd's own `snap remove --revision` runs). The
  shared parser lives in `appector/snap_revisions.py`, so the Tools
  page, the flow and the helper read one definition of "disabled"
  (roadmap §8 deferral lifted — upstream ships the command).
* **N-11 Disk-usage visualization (shipped):** a squarified treemap
  above the Biggest-applications rows — one rectangle per app, area
  proportional to its measured bytes, drawn straight in
  `do_snapshot` with Gsk nodes (the §13.11 screenshot probe proved
  the technique), pure-geometry `layout()` kept unit-testable on its
  own; the memorable answer to "what eats my 40 GB".
* **N-12 Changelog pane per update (shipped):** `apt changelog` /
  Flatpak commit messages behind the "Update available" flag, turning
  it into a decision. Three doors onto one `Adw.Dialog` pane — a
  "Changelog" button on each results-dialog row, the flag itself in
  the Updates column, and the grid's "View Changelog" context entry —
  all gated on the manager actually having a changelog (Snap has
  none). The fetch runs user-scope in-process: `apt -qq changelog`
  with `PAGER=cat` (no spawned pager, no acquire progress in the
  text), `flatpak remote-info --log` with the origin remote and the
  exact ref the check read off `remote-ls` (id→ref probe only for the
  grid path), every refusal a sentence the pane can show.
