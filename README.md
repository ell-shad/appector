# Appector

<img src="assets/icons/hicolor/256x256/apps/com.appector.appector.png" width="96" align="right" alt="Appector icon">

A desktop app to see, install and remove software on Debian-based Linux.

> **Beta software.** Review every preview before confirming. Use at your own risk.

## Features

- List APT, Snap, Flatpak, AppImage and manually installed apps
- Uninstall or install in batches, including `.deb`, `.flatpakref`, `.flatpak` bundles, AppImage and Flathub, with drag and drop
- Find duplicates and check APT, Snap and Flatpak apps for updates
- Export the app list (CSV/JSON), back up and restore
- Clean up APT and Flatpak leftovers (experimental)

## Screenshots

<p align="center">
  <img src="assets/screenshots/appector-grid-view.png" alt="Grid view" width="49%">
  <img src="assets/screenshots/appector-list-view.png" alt="List view" width="49%">
</p>
<p align="center">
  <img src="assets/screenshots/install-flathub.png" alt="Install from Flathub" width="32%">
  <img src="assets/screenshots/install-files.png" alt="Install from files" width="32%">
  <img src="assets/screenshots/cleanup-residuals.png" alt="Cleanup and residuals" width="32%">
</p>

## Install

Add the signed APT repository once, and `apt upgrade` will keep Appector up to date:

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://raw.githubusercontent.com/ell-shad/appector/main/apt/keys/appector-archive-keyring.asc \
  | sudo tee /etc/apt/keyrings/appector-archive-keyring.asc > /dev/null
echo "deb [signed-by=/etc/apt/keyrings/appector-archive-keyring.asc] https://ell-shad.github.io/appector stable main" \
  | sudo tee /etc/apt/sources.list.d/appector.list > /dev/null
sudo apt update && sudo apt install appector
```

Or download the `.deb` and `SHA256SUMS` from [Releases](https://github.com/ell-shad/appector/releases):

```bash
sha256sum --check SHA256SUMS
sudo apt install ./appector_<version>_all.deb
```

To uninstall: `sudo apt remove appector`

## Build from source

```bash
sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0 dpkg
python3 run.py                             # run (privileged actions need the .deb)
./scripts/build-deb.sh                     # package
python3 -m unittest discover -s tests -v   # test
```

## Headless commands

For scripting (no display needed):

```bash
appector list                    # human-readable inventory
appector list --json             # one JSON object per line
appector leftovers --json       # leftover folders from removed apps
appector check-updates           # exit 0 = none, 1 = updates available
appector install app.deb         # staged preview only; exits 100
appector install app.deb --yes   # consent + run it
appector --help                  # everything, with exit codes
```

`appector list --json | jq` is never polluted. Exit codes: `0` success,
`1` failure, `2` usage error, `100` actionable (updates available, or
`install` preview awaiting `--yes`).

## Good to know

- The target is Ubuntu 26.04 amd64, not yet verified by install testing. Other Debian-based systems are untested.
- Backups don't include application binaries or full system configuration. Use a tool like Timeshift for that.

## More

[Full guide](docs/GUIDE.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Report a bug](https://github.com/ell-shad/appector/issues)

## License

[GPL-3.0](LICENSE) © 2026 Elshad Guliyev. Not affiliated with Debian, Ubuntu, Canonical, Flathub or the Snap Store.
