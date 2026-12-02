# Tracking: APT repository issues #29 and #30

This document tracks the two open issues in
[ell-shad/appector](https://github.com/ell-shad/appector) that affect the
published APT repository. Each issue has a root cause, a set of milestones,
acceptance criteria, and the evidence that closes it.

Status legend: ⬜ not started · 🟡 in progress · ✅ done · ⛔ blocked

## Summary

| Issue | Title | Root cause | Code fix | Test | Deploy | Close |
|---|---|---|---|---|---|---|
| [#29](https://github.com/ell-shad/appector/issues/29) | APT repository refresh failed | `listed()` rejects `sha256sum ./*.deb` manifests written as `./name`, so the newest release (v0.3.1) is refused as unverifiable and the weekly refresh never re-signs | ✅ | ✅ | ✅ | ✅ closed |
| [#30](https://github.com/ell-shad/appector/issues/30) | Error When Fetching Updates From Terminal | The repository only shipped `binary-all` and `Architectures: all`, so amd64 apt prints "Skipping acquire … doesn't support architecture 'amd64'" | ✅ | ✅ | ✅ | 🟡 awaiting reporter confirmation |

Both issues must be fixed **in that order**: #29 restores the ability to
re-sign and publish fresh metadata, and #30 then changes what that metadata
advertises. Closing either issue without a successful refresh leaves the
archive on its way to expiry (`Valid-Until` is 30 days).

CI gates (`.github/workflows/ci.yml`) now run on every build alongside the
existing lint and unit tests: a backfill of the **real** release assets
(exposes the `./name` manifest of #29) and
`scripts/check-apt-repository.sh`, which builds a signed copy, runs the
`verify-apt-repo.sh` gate and drives a real apt client against it
(exposes the missing amd64 index of #30).

---

## Issue #29 — APT repository refresh failed

Failing run: <https://github.com/ell-shad/appector/actions/runs/46431222478>

### Root cause

The `refresh` job fails in **Backfill releases that never reached the pool**:

```text
error: release v0.3.1 is the newest release and must be published:
its SHA256SUMS does not list appector_0.3.1_all.deb, so it cannot be verified
```

`v0.3.1` does ship `appector_0.3.1_all.deb` and `SHA256SUMS`, and the checksum
matches. The manifest records the path as `./appector_0.3.1_all.deb` because
`.github/workflows/release.yml` generated it with `sha256sum ./*.deb`.
`sha256sum --check` accepts that form, but the `listed()` helper in
`scripts/fetch-release-debs.sh` compared the manifest name to the basename
after stripping only a `*` marker, so `./name != name` and the newest release
was refused. Lenient mode cannot help: `skip_release()` hard-fails whenever the
tag equals `$newest_tag`.

### Milestones

| # | Milestone | Status | Evidence |
|---|---|---|---|
| M1 | Diagnose the failing run | ✅ | Job log: failing step, error text, `SHA256SUMS` content with `./` prefix |
| M2 | Fix `listed()` to accept `./name` (and `*name`) | ✅ | `scripts/fetch-release-debs.sh` |
| M3 | Regression test for a `./` manifest on the newest release | ✅ | `ReleaseBackfillTests.test_a_manifest_of_dot_slash_names_is_accepted` |
| M4 | Harden manifest generation to bare basenames | ✅ | `.github/workflows/release.yml` (`sha256sum *.deb`) |
| M5 | Land the changes and re-run the refresh | ✅ | PR #31 merged; refresh run [46890085823](https://github.com/ell-shad/appector/actions/runs/46890085823) green |
| M6 | Verify a re-signed, non-expired archive; close issue #29 | ✅ | `Valid-Until: Fri, 01 Jan 2027`; signed `apt-get update` against the live repo succeeds; issue closed |

### Acceptance criteria

- [x] `gh workflow run "Publish APT repository" --ref main -f refresh=true`
      succeeds through **Re-sign the repository metadata**, **Verify the
      repository before publishing**, and **Publish to GitHub Pages**.
- [x] `https://ell-shad.github.io/appector/dists/stable/InRelease` verifies
      against `apt/keys/appector-archive-keyring.asc` and carries a
      `Valid-Until` at least ~30 days out.
- [x] `appector_0.3.1_all.deb` is present in
      `pool/main/a/appector/` and listed in `main/binary-all/Packages`.
- [x] Issue #29 is closed with a link to the successful run.

### Verification

```bash
gh workflow run "Publish APT repository" --ref main -f refresh=true
gh run watch   # or open the run URL
curl -fsS https://ell-shad.github.io/appector/dists/stable/InRelease | head
```

---

## Issue #30 — apt says repository "doesn't support architecture 'amd64'"

Reported on Debian 13.8.0 `amd64`, Appector v0.3.1:

```text
N: Skipping acquire of configured file 'main/binary-amd64/Packages' as repository 'https://ell-shad.github.io/appector stable InRelease' doesn't support architecture 'amd64'
```

### Root cause

The `.deb` is fine: it is `Architecture: all`, which installs on `amd64`. The
gap is in the repository metadata. `scripts/build-apt-repo.sh` scanned only
`binary-all`, set `Architectures: all`, and published no
`main/binary-amd64/Packages`. On an amd64 host apt requests
`main/binary-amd64/...` first; when Release does not list it, apt prints the
`Skipping acquire` notice. (apt can fall back to `binary-all`, so the package
still installs on apt versions with that fallback; the notice is the reported
symptom.)

### Milestones

| # | Milestone | Status | Evidence |
|---|---|---|---|
| M1 | Diagnose: `Architecture: all` package, `Architectures: all`, no `binary-amd64` | ✅ | Release/InRelease fetched from Pages; `dpkg-deb -f … Architecture` = `all` |
| M2 | Publish `binary-amd64` indexes and list `amd64` in Release | ✅ | `scripts/build-apt-repo.sh` |
| M3 | Verify Release checksums cover every advertised target | ✅ | `test_every_index_file_present_is_checksummed` (now walks every `binary-*`) |
| M4 | Regression test that every advertised architecture ships the index | ✅ | `test_every_advertised_architecture_ships_the_all_index` |
| M5 | apt-level test: no notice, index fetched, package visible | ✅ | `AptClientBehaviourTests` (real `apt-get update` + `apt-cache policy` in an isolated apt root) |
| M6 | Land the changes and re-run the refresh | ✅ | PR #31 merged; refresh run [46890085823](https://github.com/ell-shad/appector/actions/runs/46890085823) green; live repo now serves `binary-amd64` |
| M7 | Verify on Debian 13 `amd64`; close issue #30 | 🟡 | Verified against the live repo from this machine (apt fetches `stable/main amd64 Packages`, zero architecture notices); awaiting the reporter's Debian 13 confirmation |

### Acceptance criteria

- [x] `Release`/`InRelease` carry `Architectures: all amd64`.
- [x] `https://ell-shad.github.io/appector/dists/stable/main/binary-amd64/Packages`
      returns 200 and lists the same `Architecture: all` packages as
      `binary-all`.
- [x] `scripts/verify-apt-repo.sh` passes (Release checksums cover
      `binary-amd64` and its `by-hash` copies).
- [ ] On Debian 13 `amd64`, `apt-get update` no longer prints
      `Skipping acquire … doesn't support architecture 'amd64'`, and
      `apt-get install appector` still works. *(Verified on the live repo
      from this machine; the reporter has been asked to confirm on Debian
      13.8.0.)*
- [ ] Issue #30 is closed with a link to the successful run.

### Verification

```bash
curl -fsS https://ell-shad.github.io/appector/dists/stable/Release | grep '^Architectures:'
curl -fsS -o /dev/null -w '%{http_code}\n' \
  https://ell-shad.github.io/appector/dists/stable/main/binary-amd64/Packages
# then, on an amd64 machine with the repository configured:
sudo apt-get update
apt-cache policy appector
```

---

## Current state and next actions

Merged to `main` in [PR #31](https://github.com/ell-shad/appector/pull/31)
(commit `31be672`, merge `6daae1f`); CI green on the branch and on `main`:

- `scripts/fetch-release-debs.sh` — `listed()` now strips a leading `*` and a
  leading `./` before comparing a manifest entry to the package basename.
- `.github/workflows/release.yml` — generates `SHA256SUMS` with bare
  basenames (`sha256sum *.deb`).
- `scripts/build-apt-repo.sh` — publishes a copy of the `all` index under
  `main/binary-amd64/` and lists `Architectures: all amd64`, checksumming
  every shipped index (including `by-hash` copies) in `Release`.
- `tests/test_apt_repository.py` — regression tests for the `./` manifest,
  for every advertised architecture shipping an index, and an apt-level test
  asserting no `Skipping acquire` notice and a visible candidate.
- `scripts/check-apt-repository.sh` — committed end-to-end check: build a
  signed copy, run the `verify-apt-repo.sh` gate, then drive a real
  `apt-get update` / `apt-cache policy` against it in an isolated apt root
  (no root, no host apt state). It fails on either issue's root cause.
- `.github/workflows/ci.yml` — every build now runs that check, plus a
  backfill of the **real** GitHub release assets (which is what exposes the
  `./name` manifest of v0.3.1), alongside the existing lint and unit tests.

Refresh re-run: [46890085823](https://github.com/ell-shad/appector/actions/runs/46890085823)
— every step green. Published metadata: `Date: Wed, 02 Dec 2026 13:19:39
+0000`, `Valid-Until: Fri, 01 Jan 2027 13:19:39 +0000`, `Architectures: all
amd64`, `main/binary-amd64/Packages` → HTTP 200, and a signed `apt-get
update` against the live repository fetches `stable/main amd64 Packages`
with zero architecture notices and resolves `appector 0.3.1`.

Remaining:

1. Issue #29 is **closed**.
2. Issue #30 stays open until the reporter confirms on Debian 13.8.0
   `amd64` that the notice is gone (comment posted with the evidence);
   close it once confirmed.
