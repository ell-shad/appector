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
**v0.4.2**. Security fixes target that latest release, and older releases are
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
in `appector/updater.py` checks the manifest with `gpgv` against that keyring
before a downloaded update may be installed, and falls back to the
release-page instructions when `gpgv` is unavailable rather than pretending a
payload was verified. (The download-and-install flow that calls it lands with
the rest of the self-update feature.)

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
The in-app checker only opens a release page; it does not download or install
package files.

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
