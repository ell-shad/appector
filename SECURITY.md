# Security policy

## Reporting a vulnerability

Please do not report an exploitable vulnerability in a public issue.

The Appector source repository is public. If GitHub private vulnerability
reporting is enabled for `ell-shad/appector`, use the repository's **Report a
vulnerability** flow. If it is not enabled, contact the repository owner
privately through GitHub and ask for a secure reporting channel. Do not send
credentials, personal logs, or exploit details through a public issue.

Include the affected Appector version, distribution and architecture, impact,
and minimal reproduction steps. Redact usernames, home paths, tokens, and
installed-application lists.

## Supported versions

Appector publishes full releases only; the newest published release is
**v0.5.0**. Security fixes target that latest release, and older releases are
not maintained. Upgrade through the APT repository (or install the newest
`.deb`) and re-check the problem there before reporting an issue that may
already be fixed.

A release marked as a pre-release is not a supported version: GitHub excludes
it from the in-app update check and it is never published to the stable APT
repository. The APT repository is the stable channel; files attached to GitHub
Releases are downloads, not a configured package source.

## Release integrity

The release workflow attaches Debian packages, `SHA256SUMS` and a detached
signature `SHA256SUMS.asc` to GitHub Releases, and generates GitHub
build-provenance attestations for the package. Attestations are not available
until a release workflow succeeds.

`SHA256SUMS.asc` is signed with the same archive key that signs the APT
repository metadata (see below), inside the `public-release` environment —
the signing key is only used after a reviewer approves the release, and a
release whose checksums cannot be signed is not published. The package ships
the matching public key at
`/usr/share/keyrings/appector-archive-keyring.gpg`: `verify_checksum_signature()`
in `appector/updater.py` checks the manifest with `gpgv` against that keyring.
A signature that exists but does not verify fails the update closed; a host
without `gpgv` or without the keyring (or a release published before signing
existed) is reported as *unverified* instead of being passed off as verified —
in that case the download still has to satisfy two independent SHA-256 checks
(the manifest and GitHub's own asset `digest` field) plus the `dpkg-deb`
metadata checks before a package is offered for installation at all.

To verify manually:

```sh
gpgv --keyring /usr/share/keyrings/appector-archive-keyring.gpg \
  SHA256SUMS.asc SHA256SUMS
sha256sum --check SHA256SUMS --ignore-missing
```

(or `gpg --import apt/keys/appector-archive-keyring.asc && gpg --verify
SHA256SUMS.asc SHA256SUMS` from a source checkout). Users can additionally
verify package provenance with
`gh attestation verify ./appector_<version>_all.deb --repo ell-shad/appector`.

## In-app download of a release

When no APT source backs the installed package, the update check can download
a newer release itself. The trust chain, in order:

1. only the exact assets `appector_<version>_all.deb`, `SHA256SUMS` and
   `SHA256SUMS.asc` are accepted, and only from the release's own
   `github.com/…/releases/download/<tag>/…` URL — redirects are followed only
   to GitHub's asset hosts, everything else is refused before a socket opens;
2. the files stream into a private cache directory (`0700`, files `0600`,
   symlink-safe, size-capped, partial files removed on failure or cancel);
3. verification runs `SHA256SUMS` → `gpgv` → `dpkg-deb` as described above and
   discards every downloaded file on any mismatch;
4. the release notes, size, SHA-256 digest and install source are shown, and
   only an explicit consent hands the package to the ordinary package review
   and the Phase-0.3 plan-bound privileged install.

There is no silent install, no command executed from the download, and no
self-replacing binary: the running process keeps its own code until you
restart it.

## Inventory and app-data backup and restore

A backup file is **untrusted input**, exactly like a request that reaches
the privileged helper, even though it never does:

1. reading refuses symlinks and non-regular files, caps the manifest (16 MiB
   compressed, 64 MiB after decompression), and gates on `kind` and `schema`
   — an unknown schema is refused outright, never half-applied;
2. every `apps[]` entry is re-validated field by field, and each
   `manager`/`package_id` pair must satisfy the *same* regexes the helper
   enforces (`SAFE_PACKAGE_ID_RE`, the snap/flatpak rules) — a package id
   such as `firefox; rm -rf /` or one containing a newline refuses the
   whole file;
3. the manifest contains no secrets (Appector keeps none), no binaries and no
   credentials — only inventory rows, preferences the user chose, and
   `manager::package_id` marks. Application data lives separately in a
   `<backup>.data` sidecar: one `.tar.gz` per existing Flatpak
   `~/.var/app/<id>` or Snap `~/snap/<name>/common` directory, with caches
   excluded and capped at 256 MiB per archive and 1 GiB total. Sidecars can
   contain personal or sensitive application data, so treat the backup file
   and its sidecar as private data;
4. creation and restore writes are atomic, symlink-safe and user-only
   (`0600` manifest; the sidecar directory is created `0700`). Sidecar archive
   names and members are validated before extraction: absolute paths,
   traversal, duplicate archive names and unsafe member names refuse the
   restore, and extraction runs unprivileged.

Restore is plan-bound like every mutation: the selection is previewed, the
APT transaction is simulated (an install that would remove anything is
refused), and execution runs through three plan-bound helper actions —
`apt-install`, `snap-install`, `install-flatpak-system` — each with its own
polkit entry requiring authentication on every run (`auth_admin`, never
cached). Version pins are re-simulated root-side, so a version that
disappears between preview and execution fails loudly instead of silently
installing something else. Flatpak user-scope installs and AppImage
re-copies run unprivileged, an AppImage is only re-copied from a local file
that still exists, and a backup never downloads anything. App-data archives
are unpacked last, unprivileged, only into destinations recorded under the
user's home; every existing non-empty destination is left untouched.

Pre-purge conffile backups are written by the helper under the root-owned
`/var/backups/appector/<uid>/` tree (newest 10 retained, 500 MiB total-size
cap, `0700` directories and user-only files). `restore-conffiles` and
`undo-last-operation` are plan-bound `auth_admin` helper actions that resolve
backups root-side, enforce a manifest size cap and traversal-safe backup
paths, and write only into allowlisted system directories. `enable-apt-repo`
accepts only HTTPS URLs without whitespace, downloads the keyring before
writing anything, and writes the `signed-by=` source entry and keyring
atomically.

## APT repository signing key

The APT repository metadata is signed with a dedicated archive key held as
the `APPECTOR_GPG_KEY` repository secret (see ADR-0003's release notes and
`scripts/generate-apt-signing-key.sh`). The matching public key is committed
at `apt/keys/appector-archive-keyring.asc` so it is reviewable in pull
requests; the release workflow refuses a mismatch between the committed key
and the signing secret.

### Key rotation

1. Generate a new key: `./scripts/generate-apt-signing-key.sh` (never reuse
   the old key material).
2. Commit the new public key to `apt/keys/appector-archive-keyring.asc`
   **alongside** the old one, and ship *both* in the published
   `appector-archive-keyring.asc` for at least one release cycle, so
   existing users can roll forward without manual steps. The packaged
   `/usr/share/keyrings/appector-archive-keyring.gpg` is dearmored from
   that same file at build time, so it follows automatically — as does
   every `SHA256SUMS.asc`, which is signed with this key.
3. Update the `APPECTOR_GPG_KEY`, `APPECTOR_GPG_KEY_ID` and
   `APPECTOR_GPG_PASSPHRASE` secrets.
4. Publish the next release; verify the published metadata verifies under
   both keys.
5. Remove the old public half only after the minimum supported version has
   shipped with the new key (one release cycle).

### Key revocation / compromise

1. Revoke the compromised key and commit the revocation certificate to
   `apt/keys/`.
2. Immediately stop publishing: disable the `public-release` environment so
   the APT workflow cannot sign with the compromised key.
3. Announce the compromise with the revocation fingerprint in the release
   notes of the next release and in the repository README.
4. Rotate per "Key rotation" above; the first release signed with the new
   key must instruct users to re-import the keyring (the announcement
   covers this).
5. A `workflow_dispatch` run of the APT workflow prints the archive public
   key; use it to confirm which key is currently configured.

### Repository metadata hygiene

Release metadata carries `Valid-Until` (30 days) so a stale mirror cannot be
served indefinitely, and `Acquire-By-Hash: yes` indexes so mirror updates
are atomic for clients. The window is wider than the release cadence and a
scheduled workflow re-signs and republishes the metadata weekly, so the
archive only expires if that automation has been broken for a month. The
pool retains the newest five releases and the index lists every retained
version, so in-flight updates from a previous release and explicit version
pins still resolve; older packages are removed only after the retention
window. Releases that were only ever attached to GitHub Releases are
backfilled into the pool from their assets — on every publish and on the
weekly refresh — and each asset is checked against that release's
`SHA256SUMS` before it is served; a package its manifest does not name is
never served.

A failed refresh opens an issue on this repository, assigned to its owner,
and adds to that same issue while it stays open. That is the signal that the
automation has stopped keeping the archive alive: without it, a broken weekly
run would only surface weeks later as expired metadata on users' machines.
If no refresh has run for a while — for example because GitHub disabled the
schedule on a quiet repository — no failure is reported, so a healthy
archive is also worth a periodic `apt update` against it.
