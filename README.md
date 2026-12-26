# Appector

Appector is a desktop app for listing, removing or installing software
and performing package-management tasks on Linux. It can list APT, Snap,
Flatpak, AppImage, and detected manual installs; install local `.deb`,
`.flatpakref`, `.flatpak`, and AppImage files; and preview selected cleanup
operations.

<p align="center">
  <img src="assets/icons/hicolor/256x256/apps/com.appector.appector.png" width="160" alt="Appector app icon: a package box and magnifying glass">
</p>

## Screenshots

<p align="center">
  <img src="assets/screenshots/appector-grid-view.png" alt="Appector grid view" width="900">
  <br><br>
  <img src="assets/screenshots/appector-list-view.png" alt="Appector list view" width="900">
  <br><br>
  <img src="assets/screenshots/install-files.png" alt="Install apps from files dialog" width="900">
  <br><br>
  <img src="assets/screenshots/install-flathub.png" alt="Install apps from Flathub dialog" width="900">
  <br><br>
  <img src="assets/screenshots/cleanup-residuals.png" alt="Cleanup residuals dialog" width="900">
</p>

## Features

- Uninstall existing apps installed from different sources: manually, APT, snap, AppImage, Flatpak. Batch uninstall is also supported.
- Install applications from .deb, .AppImage, .flatpakref, .flatpak bundle files or directly from FlatHub URL/ID. Batch install is also supported, as well as drag & drop.
- Find duplicate application in the system.
- Every launcher of a multi-app package gets its own row (SoftMaker
  FreeOffice shows PlanMaker, TextMaker and Presentations separately);
  marking any of its rows marks the package once, and removal uninstalls
  it once.
- Check for application updates in one place. (APT, Snap and Flatpak
  installed apps; manually installed apps and AppImages are not checked)- Export existing app list as CSV or JSON.
- Create a portable backup (app inventory, settings, staged marks, and
  Flatpak/Snap application data) and restore it on this or another machine.
- (EXPERIMENTAL)Remove APT, Flatpak residuals.
- Clean your Trash, your stale `/tmp`/`/var/tmp` files and the thumbnail
  cache, plus the APT package cache, obsolete cached package versions and
  the cached package lists (**Tools → Clean up…**): each option is
  measured first, confirmed, and — for the system rules — executed
  through the privileged helper against a built-in rule, with no custom
  paths or scripts. Age threshold and keep list live in **Settings… →
  Cleanup**. The three cleanup entries are one chooser — **Tools → Clean
  up…** lists your files, the system rules, **App leftovers…** and
  **Residual configurations…** in one dialog.
- Remove folders left behind by applications you uninstalled
  (**Tools → Clean up… → App leftovers…**): offered only when the system's
  own records prove the app is gone, with exact paths and sizes, your
  keep list and age threshold, and a re-check right before deletion.
  **Settings… → Cleanup → Auto-remove leftovers on uninstall** cleans
  them right after a successful removal instead of waiting for you to
  ask.
- Filter the app list by scope: all items, applications only, or system items only.

## Architecture

Behavior-changing decisions are recorded in `docs/decisions/`:

- [ADR-0001: Gate every APT residual purge behind a full pre-flight](docs/decisions/0001-gate-apt-residual-purge.md)
- [ADR-0002: Split safety policy, process execution, and the residual subsystem](docs/decisions/0002-split-safety-policy-and-residual.md)
- [ADR-0003: A dedicated privileged helper replaces `pkexec sh -c`](docs/decisions/0003-privileged-helper.md)

Module layout:

| Module | Responsibility |
|---|---|
| `appector/policy.py` | Removal safety decisions. No I/O. |
| `appector/_proc.py` | Command execution, apt lock, activity log. |
| `appector/residual.py` | APT residual-configuration purge end to end. |
| `appector/actions.py` | Install/update/remove across apt, snap, Flatpak, AppImage. |
| `appector/managers/flatpak.py` | The Flatpak surface (remotes, installs, cleanup). |
| `appector/scanners.py` | Discovery of installed apps. |
| `appector/plans.py` | Confirmed-transaction plans (consent binding). |
| `appector/paths.py` | XDG-aware state/cache locations + legacy migration. |
| `appector/helper.py` + `helper/` | The privileged helper and its polkit policy (ADR-0003). |
| `appector/helper_client.py` | Client side of the helper protocol. |
| `appector/window.py` | GTK/libadwaita main window (composition). |
| `appector/ui/` | Dialogs and task plumbing (progress, confirm, review, details, install). |

Every privileged operation — .deb installs, APT remove/purge/autoremove,
Snap and system-Flatpak removals, updates and residual purges — runs
through `appector-helper`, a dedicated root-owned program with one polkit
action per operation, so the authorization prompt names exactly what will
happen. Running Appector from a source checkout without the packaged
helper refuses privileged operations with an explanation instead of
silently degrading.

## Limitations
- Appector only supports Debian based distributions at the moment.
- Backups cover the app inventory, restorable settings, staged marks, and
  Flatpak/Snap application data. They do not include application binaries,
  APT system configuration outside Appector's pre-purge conffile backups,
  encryption, or conflict handling for an existing non-empty app-data restore
  destination. For full system recovery use your distribution's tools.
- Scheduled automatic backups exist in the backend (`auto_backup` settings in
  `settings.json`), but are not yet configurable in the Settings dialog; they
  are inventory-only, without app-data archives.

## Download and install

The source repository is public:
[`ell-shad/appector`](https://github.com/ell-shad/appector). Binary `.deb`
packages are attached to that same repository's GitHub Releases, and the
matching source is available from the same public repository and release tag
(including GitHub's source archive). The `.deb` also contains Appector's
Python source files.

Download `appector_<version>_all.deb` and `SHA256SUMS` from the GitHub
Releases page. Verify the checksum in the same directory, then install:

```bash
sha256sum --check SHA256SUMS
sudo apt install ./appector_<version>_all.deb
```

Appector can also fetch and verify that release itself from
**Check for Appector updates…** — see
[Appector updates and network use](#appector-updates-and-network-use).

### Upgrading an existing installation

The recommended way to install and upgrade Appector is the APT repository
below. It is the only method through which `apt upgrade` and Ubuntu Software
Center can offer Appector updates.

Until you have added it, upgrade a manual installation with:

```bash
sudo apt install ./appector_<version>_all.deb
```

That performs a normal versioned upgrade, exactly like installing the first
time.

### Installing from the APT repository

Appector publishes a signed APT repository. Adding it is a one-time setup;
afterwards `apt upgrade` and Ubuntu Software Center both track new releases.

```bash
# 1. Install the archive signing key. The key is committed to the source
#    repository, so it can be reviewed before you trust it.
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://raw.githubusercontent.com/ell-shad/appector/main/apt/keys/appector-archive-keyring.asc \
  | sudo tee /etc/apt/keyrings/appector-archive-keyring.asc > /dev/null

# 2. Add the repository, restricted to the key above.
echo "deb [signed-by=/etc/apt/keyrings/appector-archive-keyring.asc] https://ell-shad.github.io/appector stable main" \
  | sudo tee /etc/apt/sources.list.d/appector.list > /dev/null

# 3. Refresh and install.
sudo apt update
sudo apt install appector
```

The `signed-by` option is what makes this safe: apt will refuse the repository
unless its metadata is signed by exactly that key. To confirm what you trusted:

```bash
gpg --show-keys --with-fingerprint \
  /etc/apt/keyrings/appector-archive-keyring.asc
```

`apt-key` is deprecated and removed from newer releases; use the `gpg`
command above instead.

That fingerprint must match the one printed at the end of
`scripts/generate-apt-signing-key.sh`. (The keyring file is provided only
for use with older `apt-key` installations — on newer `apt` the
`signed-by` directive is used instead.)

To upgrade later:

```bash
sudo apt update && sudo apt upgrade appector
```

**To remove the repository**, delete both files and refresh:

```bash
sudo rm /etc/apt/sources.list.d/appector.list
sudo apt update
```

Note that pre-releases are never published to this repository, so it always
tracks full releases only.

### Why a downloaded .deb does not upgrade in Ubuntu Software Center

If you install from a downloaded `.deb` and later open a newer one in Ubuntu
Software Center, Software Center reports Appector as *already installed*
instead of offering the upgrade. Release packages were not published through an
APT repository, so there was no configured source offering a newer candidate
version. Software Center resolves a local `.deb` by package name and, finding
`appector` already installed, stops there. This is a property of how PackageKit
handles local packages, not a defect in the package. Adding the APT repository
above fixes it, as does `sudo apt install ./appector_<version>_all.deb`.

### Upgrading from an earlier version

Appector checks for updates on demand from **Check for Appector updates…** in
the About dialog (main menu → About Appector). It first asks the locally
configured APT repository — a read of
the package lists only, no network of its own and no authentication — and,
when that source is not configured, falls back to GitHub's Releases API. From
there it can download and verify the release itself, or open the release page
so you can fetch the files by hand (see
[Appector updates and network use](#appector-updates-and-network-use)). It
never installs anything without your confirmation.

Note that GitHub does not return pre-releases from the "latest release"
endpoint, so a version published as a pre-release will not be offered by the
in-app check even though it appears on the Releases page.

Launch **Appector** from the applications menu or run `appector`. The package
declares GTK 4, libadwaita, PyGObject, and GdkPixbuf introspection packages as
system dependencies; `apt` installs these. Optional package managers such as
Snap and Flatpak are not required. `Architecture: all` means the Python files
are architecture-independent; it does not mean every target architecture has
been tested. Do not run the GUI as root; privileged operations use system
authorization prompts when available. Removal of manual app files that would
require administrator privileges is intentionally refused; remove such apps
with their package manager or another reviewed system-administration method.

`appector --help` shows the available launcher options and `appector --version`
prints the installed version.

To remove Appector:

```bash
sudo apt remove appector
```

To remove its system package configuration as well:

```bash
sudo apt purge appector
```

These commands do not remove Appector's per-user state or AppImages.

## Supported systems

The initial target is Ubuntu 26.04 amd64, matching the audit host. The package
was built and statically validated on that host, but it has not yet been
installed or integration-tested there, so this is a target rather than a
verified support claim. `Architecture: all` means the Python files are
architecture-independent; it does not establish compatibility with arm64 or
other distributions. Debian stable, older Ubuntu releases, Linux Mint,
Pop!_OS, and Raspberry Pi OS need their own compatibility and install tests
before support is claimed.

## Usage and destructive actions

Refresh the installed-app list, search and filter it, inspect an app's details,
and use the main menu for installation, exports, update checks, and maintenance.
Removal and cleanup can delete packages, package configuration, or files.
Review each preview and confirmation carefully; package-manager transactions
can affect dependencies beyond the selected app.

Before installing local `.deb` files, Appector stages an unchanged private
copy, displays package name/version/architecture/maintainer/dependencies,
file size and SHA-256, and shows an APT transaction simulation. Installation
is blocked if metadata or the transaction preview cannot be produced, or if
the package architecture does not match the system. The hash identifies the
selected file but does not authenticate its publisher; local package
signatures/origin are not verified. Installing a `.deb` can run maintainer
scripts with administrator privileges. Only continue if you trust its source
and approve the packages/actions shown. Review the final APT prompt too,
because system state or package sources can change after the simulation.

When Appector purges APT residual configurations it first backs up dpkg-listed
conffiles under:

```text
/var/backups/appector/<uid>/
```

The backup is written by the privileged helper and includes a `manifest.json`
and copies under `files/`. Appector keeps only the newest 10 complete purge
backups and prunes older ones (incomplete backups are deleted first), with a
500 MiB total-size cap. Use **Clean up… → Residual configurations… →
Browse…** to inspect the
saved manifests and file records. Every complete backup offers **Restore
conffiles…**, and the cleanup dialog offers **Undo last purge…** for the
newest purge. Both preview the exact packages and paths, require confirmation
and polkit authorization, resolve the root-owned backup root-side, and
restore only into allowlisted system paths. Do not blindly copy an entire
backup tree over the filesystem. If the backup is incomplete, Appector refuses
to start the purge.

Residual purging is gated before anything is removed: package names are
validated, dpkg residual (`rc`) state is verified, `apt-get --simulate purge`
must confirm the exact selection, and the backup must complete. The `rc` state
is re-checked after the backup so a package that was reinstalled in the
meantime is not purged as if it were only residual configuration. Appector
blocks a purge whose simulation touches packages beyond the selection, and
only covers dpkg-registered conffiles: maintainer `postrm` scripts can delete
additional files, which is why the simulation is the authoritative preview.

### Cleaning files, caches and app leftovers

**Tools → Clean up…** opens one chooser listing every cleaner — your
files, the system rules, **App leftovers…** and **Residual
configurations…** — and each option opens its existing preview. The
built-in cleaners come in two groups.

**Your files** (no administrator rights needed): your **Trash**, your own
stale files in `/tmp` and `/var/tmp` (six hours old or more, never
directories, sockets or other users' files), and the **Thumbnail cache**.
Each measures what it would remove and shows that number before anything
is deleted, then asks for confirmation. **Settings… → Cleanup** tightens
the age threshold (only ever to delete less) and holds a keep list of
absolute paths the cleaners must preserve; the confirm dialog repeats the
keep list so you see what is protected.

**System (administrator)**: the downloaded `.deb` files under
`/var/cache/apt/archives` (**APT package cache**), only the cached
versions no source offers anymore (**Obsolete APT package versions**),
and the cached package lists under `/var/lib/apt/lists` (**APT package
lists**). These ask for polkit authorization. The rules live in the
program itself: the request sent to the root helper names a rule, never
a path, a command or an age, and the helper re-measures the target and
refuses to run if it grew past the previewed amounts. Cleaning the lists
holds APT's locks while it works and refuses if a transaction is
running; afterwards Appector and APT show no available updates until the
package lists are updated again (**Tools → Refresh package sources…**).
Packages themselves are never removed by these cleaners — use autoremove
for orphaned dependencies.

**Your uninstalled apps' leftovers** (**Tools → Clean up… → App leftovers…**)
are found in-process, without administrator rights: this touches only your
own folders. A folder is offered only when the system's own records prove
its application is gone, matched by **exact name** — a Debian package
sitting in dpkg's *removed* state, a Flatpak app id no longer registered
with `flatpak list`, or a Snap name no longer registered with `snap list`.
Names that only a repository knows are deliberately not evidence: on a
real machine such a rule offered the live data of a running daemon and of
an office suite installed by other means, so those folders are refused
today as well, and an installed suite that owns a folder's name (a
`libreoffice` folder next to `libreoffice-core`) protects it. The dialog
lists every folder with its exact path and measured size, applies your
keep list and minimum age before anything is shown, and the check runs
again right before deletion in case the application came back meanwhile.
Deleting removes the files and then — once nothing else is left — the
emptied folder itself, including links and empty folders inside it; that
is the one place Appector removes a directory root, because the
application that expected it is gone.

### Inventory backup and restore

**Create backup…** (main menu → Backup → Create backup…) writes a versioned JSON manifest of
what is installed — one row per app (manager, package id, version, source,
installation), the restorable settings subset, and the staged removal marks —
to a file you choose (a `.gz` destination is gzipped). It snapshots the list
already on screen: no rescan and no privileged commands. AppImage entries keep
only pointers (the installed path and the launcher's recorded `file://`
source), never the image itself, and no APT/system configuration files or
application binaries are copied. The manifest is written atomically with
user-only permissions; it contains no secrets, because Appector keeps none.

For installed Flatpak and Snap apps, the backup also inventories each existing
user-data directory (`~/.var/app/<id>` and `~/snap/<name>/common`) and archives
it with caches excluded into a `<backup>.data` sidecar directory next to the
manifest, one `.tar.gz` per directory. Archives are capped at 256 MiB each and
1 GiB total, and the sidecar directory is private (`0700`). App-data archives
can contain personal or sensitive application data, so store and transfer the
backup and its sidecar accordingly.

**Restore from backup…** reads such a file — treating it as untrusted input:
it is gated on `kind` and `schema`, size-capped, and every entry is
re-validated with the same package-id rules the privileged helper enforces
for a request. The backup is compared against a live scan and shown in three
groups: already installed, missing (the restore selection), and unavailable
(with the reason — a missing package source, or an AppImage whose local file
is gone); captured app-data directories are listed as well. Restoring is
plan-bound like every other mutation: the APT set is simulated first
(recorded versions are pinned when they still resolve; otherwise the planner
falls back to the latest available version and says so in the summary), and
each package manager runs through its own helper action — `apt-install`,
`snap-install`, `install-flatpak-system` — each authenticating on every run.
Flatpak user-scope installs and AppImage re-copies run unprivileged, and an
AppImage is only re-copied from a local file that still exists; a backup never
downloads anything. Captured app-data archives are applied last, unprivileged,
only to their recorded destinations under your home directory; archives with
unsafe member paths are refused, and any existing non-empty destination is
left untouched. The summary reports what was restored, what failed and what
was unavailable; settings and staged marks are written with plain user-only
writes; the original backup file is never modified.

App data and activity state are stored per user:

- `~/.local/share/appector/appimages/` — managed AppImage copies.
- `~/.local/share/applications/` — Appector-created AppImage launchers.
- `~/.local/state/appector/actions.log` — activity log (rotated at 1 MiB, three generations kept).
- `~/.local/state/appector/marked.json` — staged removal marks.
- `~/.local/state/appector/settings.json` — preferences and cached update-check state (auto-check toggles, interval, last backup time, scheduled auto-backup settings).
- `~/.local/state/appector/ui.json` — window and view preferences.
- `~/.local/state/appector/scan_cache.json` — cached scan results for instant startup.
- `/var/backups/appector/<uid>/` — root-owned pre-purge conffile backups.

The activity log, staged removal marks, and newly generated CSV/JSON exports
are written with user-only permissions; inventory backups are `0600` with a
private app-data sidecar, and pre-purge backups live under the root-owned
backup directory. The activity log can contain package names, operation
results, and local paths; exports and backups can reveal software installed
on the machine and application data. Review them before sharing.

Staged removal marks are a to-do list, not a scheduled operation: they are
restored between sessions so an unfinished selection survives a restart, but
removal never happens without a fresh preview and confirmation.

### Headless commands

Four commands run without the GUI — the first three read-only, and
without libadwaita, so they also work over SSH:

```bash
appector list --json      # every installed app as typed JSON rows
appector updates          # APT/Flatpak/Snap updates; exit 100 = updates exist
appector leftovers --json # folders removed applications left behind
appector install pkg.deb  # preview an install; add --yes to perform it
```

JSON goes to stdout and warnings/notes to stderr, so
`appector list --json | jq` is never polluted. Exit codes: `0` success,
`1` failure or an incomplete answer, `2` usage error (including an
unsupported install file), and `100` when there is something real to act
on: updates available, or an install preview waiting for `--yes` (the
dnf convention). None of the commands ever asks for administrator
authorization: like the GUI they run as your user, and privileged work
stays behind the polkit helper. `leftovers` only detects — cleaning
stays in **Tools → Clean up…**. `appector install` without `--yes`
installs nothing: it stages and simulates the `.deb` transaction and
lists the other files, exactly like the GUI's review dialogs.
`appector <command> --help` documents each verb.

## Appector updates and network use

**Check for Appector updates…** is a manual action in the About dialog
(main menu → About Appector). It first queries the
configured APT repository for a newer `appector` candidate — reading the
package lists only, so it neither makes its own network requests nor asks for
authentication. If no APT source backs the installed package, it requests the
latest stable release metadata from
`https://api.github.com/repos/ell-shad/appector/releases/latest`.
GitHub's `latest` endpoint excludes drafts and pre-releases, so versions
published as pre-releases are not offered here. When a newer release is found,
Appector offers to **download it itself** or to open that release page — it
never installs anything on its own. Opening the page and fetching the files by
hand still works: install with `apt install ./file.deb` after reviewing the
release and package.

When the newer version comes from the APT repository, the check instead offers
to run the upgrade through that repository. The install reuses the ordinary
**Install/Update** flow, so it asks for your administrator password through
polkit and installs nothing without your confirmation; apt verifies the
package against the repository's own signature.

**Downloading the release in-app** fetches `appector_<version>_all.deb`,
`SHA256SUMS` and `SHA256SUMS.asc` — only those exact asset names, and only
from the release's own asset URL — into a private cache directory
(`$XDG_CACHE_HOME/appector/updates`, mode `0700`, files `0600`, partial
downloads removed on failure or cancel, a 64 MiB size cap, and redirects
accepted only for the release asset hosts). Before anything is offered for
installation, Appector checks the package against `SHA256SUMS`, against
GitHub's own `digest: sha256:` asset field, and — when `gpgv` and the
shipped keyring are available — the `SHA256SUMS.asc` signature, then reads the
package's name, architecture and version with `dpkg-deb` and requires it to be
newer than the installed one. Any mismatch discards the downloaded files and
fails closed. You are then shown the release notes, the size, the SHA-256
digest and the install source, and only an explicit **Install** hands the
verified package to the ordinary package review, which asks for your
administrator password (polkit). Nothing is installed silently, and Appector
never replaces its own running files.

**Cache retention:** the verified package stays in that private cache until
the next download replaces it (each download first prunes older update files
and abandoned `.part` files), so declining the install costs no re-download.
Nothing is ever executed from the cache: it is read only by the package
review and by the privileged helper's own staging step. Delete the directory
at any time — it holds only files you were offered.

### Background update checks (on by default)

Background checks are **on by default**. On first launch Appector shows a
one-time notice explaining them; the two toggles and the check interval
(Daily or Weekly) live in **Settings…** in the main menu and can be changed
at any time:

- **Check for installed app updates** runs the same availability check as
  **Check for installed app updates…** — silently, and never prompting for
  authentication. The result is shown as a banner you open when you choose
  to; nothing is updated without your confirmation. Details:
  - the first check runs shortly after the first scan has finished, at most
    once per interval, never on a metered connection, and never while
    another operation is running;
  - the banner offers **Review**, which re-runs the interactive check so
    the report you act on is always fresh, and rows found to have an
    update are flagged in the **Updates** column (**Update available**,
    otherwise a dash) — the **Has updates**
    filter chip narrows the list to them;
  - if one package source fails, the remaining results are still shown
    and marked partial with the time of the last successful check;
  - Flatpak checks each enabled remote used by installed apps separately
    (unused, disabled or removed remotes are not contacted), so a broken
    remote is reported by name without hiding healthy remotes' updates;
  - AppImage and manually installed apps are **not** covered by this
    check — update them from their own source;
  - **Refresh package sources…** (same menu) is a separate action: it is
    the only step that can ask for authentication.
- **Check for Appector updates** looks for a newer Appector in the configured
  APT repository. The check is purely local — it reads the installed version
  and the cached package lists, so it makes no network requests of its own and
  never asks for authentication. A newer version is offered as an
  **Appector X is available** banner whose **Update** button re-detects first
  (a stale offer is dismissed) and then asks for confirmation before running
  the upgrade through the existing APT flow. With no APT source backing the
  installed package the check falls back to the GitHub release metadata above:
  it reuses the last response's `ETag` so an unchanged release costs no quota,
  it is skipped entirely on a metered connection, and it is offered as the
  **Appector X.Y.Z is available — Download & install** banner whose
  **Download** button starts the verified download described above. A failed
  or skipped check keeps the last offer rather than clearing it, and the
  offer survives a restart.

With both toggles off — an explicit choice in Settings — Appector makes no
background network requests of its own. The one-time notice does not change
the toggles; it only explains that the checks are on.

There is no telemetry or analytics. Package
installation and update actions use the locally configured APT, Snap, or
Flatpak services and their configured software sources; installing from
Flathub may contact `https://dl.flathub.org/repo/flathub.flatpakrepo`.
The GitHub Releases API is the only direct Appector update-check endpoint;
an in-app update download additionally fetches the release assets from the
release's own `github.com/…/releases/download/…` URL and follows redirects
only to GitHub's asset hosts (`objects.githubusercontent.com`,
`release-assets.githubusercontent.com`). No other host is contacted for an
update, and a download whose URL leaves that list is refused before a socket
is opened.

A `.deb` installed from a GitHub Release does **not** configure an APT
repository and will not receive upgrades through `apt upgrade`. A tag matching
the version in `appector/__init__.py` builds the package, creates
`SHA256SUMS`, and publishes the assets as a release in this repository using
GitHub Actions' automatically provided token. The `public-release` Actions
environment is a publication approval gate; configure a required reviewer
before publishing.

Whether a version is published as a pre-release is decided by its changelog
heading, not by the version number: a heading suffixed with `Prerelease` is
published as a GitHub pre-release, and any other heading is published as a
full release. Only full releases appear on `/releases/latest`, so a version
meant to be offered by the in-app update check must not be marked
`Prerelease`.

Release checksums are signed: each release carries `SHA256SUMS.asc`, a
detached signature over `SHA256SUMS` made with the archive key (the same
key that signs the APT repository; see SECURITY.md for rotation and
compromise handling). The package ships the matching public key at
`/usr/share/keyrings/appector-archive-keyring.gpg`. Verify manually with:

```sh
gpgv --keyring /usr/share/keyrings/appector-archive-keyring.gpg \
  SHA256SUMS.asc SHA256SUMS
```

The release workflow is configured to
generate GitHub build-provenance attestations for the `.deb`; an attestation
will be available only after a release workflow succeeds. To verify a
downloaded package with GitHub CLI, run:

```bash
gh attestation verify ./appector_<version>_all.deb --repo ell-shad/appector
```

GitHub-generated source archives are available from the same tag and contain
the source/build scripts for that binary version.

### The APT repository is signed, and the release packages are not individually signed

The APT repository metadata is signed with a long-lived OpenPGP archive key,
so `apt update` can verify it. Release `.deb` assets attached to GitHub
Releases are **not** individually OpenPGP-signed; instead, each release's
`SHA256SUMS` manifest is detached-signed as `SHA256SUMS.asc` with the same
archive key (the public half ships at
`/usr/share/keyrings/appector-archive-keyring.gpg`), and the package has a
GitHub build-provenance attestation (see above).

That difference is intentional and worth understanding: when you install from
the APT repository, apt itself verifies a signature over the package index that
lists the file's hash. When you install a `.deb` downloaded by hand, you verify
the signed checksum manifest (Appector also checks it against GitHub's digest
and verifies `SHA256SUMS.asc` with `gpgv` when available) plus the attestation,
which is a weaker but practical guarantee. Prefer the APT repository for
day-to-day updates.

The archive key's public half is committed at
[`apt/keys/appector-archive-keyring.asc`](apt/keys/appector-archive-keyring.asc)
so its fingerprint can be reviewed in a pull request before it is trusted. The
private key never leaves the maintainer's machine except as a GitHub Actions
secret; see `scripts/generate-apt-signing-key.sh`.

## Build from source

On Debian or Ubuntu, install the runtime/build prerequisites:

```bash
sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gdkpixbuf-2.0 dpkg
```

Then, from a checkout:

```bash
python3 run.py
./scripts/build-deb.sh
```

The package builder creates `dist/appector_<version>_all.deb`. It does not
install the package or publish a release. Automated tests can be run with:

```bash
python3 -m unittest discover -s tests -v
```

The APT repository can be built locally the same way, after the `.deb`:

```bash
./scripts/build-apt-repo.sh        # writes apt-repo/
```

Without `APPECTOR_GPG_KEY` set it produces unsigned metadata, which apt will
refuse. See "Installing from the APT repository" for how a user consumes it, and
`scripts/generate-apt-signing-key.sh` for how the maintainer creates the key.

## Troubleshooting and recovery

- If an operation fails, review its details in **Activity Log** and inspect
  APT's state with `sudo dpkg --audit`.
- To complete interrupted package configuration, review the proposed changes
  and run `sudo dpkg --configure -a` if appropriate.
- For package-manager lock errors, wait for the other APT/dpkg operation to
  finish; do not remove lock files manually.
- If the desktop app cannot start, check that GTK 4, libadwaita, and PyGObject
  are installed and launch `appector` from a terminal to see diagnostic
  output.
- Before sharing logs or exports, remove personal paths and installed-software
  details that you do not wish to disclose.

Report bugs at
<https://github.com/ell-shad/appector/issues> with the distribution/release,
architecture, Appector version, and a redacted error or log excerpt. Do not
post credentials, private logs, or personal installed-app exports.

##  Disclaimer
Appector is currently in an experimental/beta stage of development. While it 
has been developed and tested with the assistance of AI tools under strict 
human review, it is not yet perfect and may contain bugs.
• Limited Backup: Appector's backup covers the app inventory, restorable
settings, staged marks, and Flatpak/Snap app-data directories (caches
excluded). It does not cover APT/system configuration outside pre-purge
conffile backups, application binaries, encryption, or conflict handling for
an existing non-empty app-data destination. For full system recovery use your
distribution's tools (for example Timeshift).
Please modify settings or manage your applications with caution.
• User Responsibility: Using this software on a live or production system is done 
entirely at your own risk. The developer(s) assume no responsibility for data loss, 
system instability, or any other issues.
This software is provided "as is", without warranty of any kind.

## License and security

Copyright © 2026 Elshad Guliyev. Appector's original application code is
distributed under the GNU General Public License version 3; see
[`LICENSE`](./LICENSE). No third-party application source or artwork is
currently bundled. Runtime libraries such as Python, PyGObject, GTK 4,
libadwaita, and GdkPixbuf are system dependencies and retain their own
licences.

Appector is not affiliated with or endorsed by Debian, Ubuntu, Canonical,
Flathub, or the Snap Store.

For security issues, follow [`SECURITY.md`](./SECURITY.md). Do not include
credentials or unredacted private logs in public reports.