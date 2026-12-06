"""AppImage install operations (ADR-0002 extraction, A-03)."""

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .._proc import _log_action
from ..paths import appimage_dir, legacy_appimage_dir

from .shared import _maybe_delete_source_file


def _desktop_entry_value(value):
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


# AppImage type magic (F9): bytes 8-11 hold the ASCII type marker; the
# older code only checked the ELF magic, so any ELF executable renamed to
# .AppImage was accepted and installed as a launcher.
APPIMAGE_HEADER_SIZE = 512
APPIMAGE_TYPE_MAGIC = {
    b"\x01": "AppImage type 1",
    b"\x02": "AppImage type 2",
}

# F-08: the outcome is a value, not a (bool, message) pair callers have to
# reinterpret by matching text. `status` is authoritative.
APPIMAGE_STATUS_INSTALLED = "installed"
APPIMAGE_STATUS_ALREADY_INSTALLED = "already-installed"
APPIMAGE_STATUS_FAILED = "failed"


@dataclass(frozen=True)
class AppImageInstallResult:
    """Result of one AppImage install; inspect `status`, never the message."""

    status: str
    message: str

    @property
    def ok(self) -> bool:
        return self.status != APPIMAGE_STATUS_FAILED

    @property
    def already_installed(self) -> bool:
        return self.status == APPIMAGE_STATUS_ALREADY_INSTALLED


def _validate_appimage_header(header: bytes):
    """(ok, reason) for the first bytes of an AppImage file."""
    if len(header) < 12 or header[:4] != b"\x7fELF":
        return False, "File is not a valid ELF AppImage"
    marker = header[8:9]
    if marker not in APPIMAGE_TYPE_MAGIC:
        return (
            False,
            "File is an ELF binary but not a type 1 or type 2 AppImage",
        )
    return True, ""


def appimage_missing_fuse_hint() -> str:
    """F9: how to run an AppImage when libfuse is unavailable."""
    return (
        "If the app fails to launch with a FUSE error, either install "
        "libfuse2 or run it with --appimage-extract-and-run."
    )


def install_appimage(path, delete_source=False):
    """Copy an AppImage into the per-user app directory and add a launcher."""
    source = Path(path).expanduser()
    if source.suffix.lower() != ".appimage":
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED, f"Not an AppImage file: {source}"
        )
    if not source.is_file():
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED, f"AppImage file not found: {source}"
        )

    try:
        with source.open("rb") as appimage_file:
            header = appimage_file.read(APPIMAGE_HEADER_SIZE)
            _ok, reason = _validate_appimage_header(header)
            if not _ok:
                return AppImageInstallResult(
                    APPIMAGE_STATUS_FAILED, f"{reason}: {source.name}"
                )
            # F9: the identity is the *content* hash — two different
            # AppImages that share a file name are different installs.
            digest_source = hashlib.sha256()
            appimage_file.seek(0)
            for chunk in iter(lambda: appimage_file.read(1024 * 1024), b""):
                digest_source.update(chunk)
            content_hash = digest_source.hexdigest()
    except OSError as error:
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED, f"Could not read AppImage {source}: {error}"
        )

    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", source.stem).strip("-") or "appimage"
    app_dir = appimage_dir()
    desktop_dir = Path.home() / ".local/share/applications"
    try:
        resolved_source = source.resolve(strict=True)
        if any(
            resolved_source.is_relative_to(root.resolve())
            for root in (app_dir, legacy_appimage_dir())
            if root.exists()
        ):
            for existing_desktop in desktop_dir.glob("app-manager-appimage-*.desktop"):
                try:
                    existing_content = existing_desktop.read_text(encoding="utf-8")
                except OSError:
                    continue
                if (
                    "X-AppManager-Installed-AppImage=true" in existing_content
                    and f"X-AppManager-AppImage-Path={resolved_source}" in existing_content
                ):
                    return AppImageInstallResult(
                        APPIMAGE_STATUS_ALREADY_INSTALLED,
                        f"Already installed: {source.stem}",
                    )
    except OSError as error:
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED,
            f"Could not resolve AppImage file {source}: {error}",
        )

    if "\n" in str(app_dir) or "\n" in str(desktop_dir):
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED,
            "AppImage installation paths cannot contain newline characters.",
        )

    digest = content_hash[:10]
    installed_image = app_dir / f"{slug}-{digest}.AppImage"
    desktop_file = desktop_dir / f"app-manager-appimage-{slug}-{digest}.desktop"

    if desktop_file.exists() or installed_image.exists():
        try:
            content = desktop_file.read_text(encoding="utf-8")
        except OSError as error:
            return AppImageInstallResult(
                APPIMAGE_STATUS_FAILED,
                "An AppImage installation already exists but could not be "
                f"read: {error}",
            )
        if (
            "X-AppManager-Installed-AppImage=true" in content
            and f"X-AppManager-AppImage-Path={installed_image}" in content
            and installed_image.is_file()
        ):
            return AppImageInstallResult(
                APPIMAGE_STATUS_ALREADY_INSTALLED,
                f"Already installed: {source.stem}",
            )
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED,
            f"An AppImage installation already exists at {installed_image}.",
        )

    try:
        app_dir.mkdir(parents=True, exist_ok=True)
        desktop_dir.mkdir(parents=True, exist_ok=True)
        # F9: install atomically — a half-written AppImage must never be
        # left behind (or launched) if the copy fails midway.
        temp_image = app_dir / f".{installed_image.name}.part"
        try:
            copy_digest = hashlib.sha256()
            with source.open("rb") as source_file, temp_image.open("wb") as target:
                for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                    copy_digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if copy_digest.hexdigest() != content_hash:
                # F9: hash while copying, so the installed bytes always
                # match the digest embedded in the file and launcher names
                # (the source could change between the two passes).
                temp_image.unlink(missing_ok=True)
                return AppImageInstallResult(
                    APPIMAGE_STATUS_FAILED,
                    f"The AppImage changed while it was being installed: "
                    f"{source.name}. Install it again.",
                )
            os.replace(temp_image, installed_image)
        except OSError:
            temp_image.unlink(missing_ok=True)
            raise
        installed_image.chmod(0o755)

        display_name = "".join(
            character
            for character in source.stem.replace("_", " ").replace("-", " ").strip()
            if character >= " " and character != "\x7f"
        )
        display_name = display_name or "AppImage"
        desktop_content = "\n".join(
            [
                "[Desktop Entry]",
                "Type=Application",
                f"Name={display_name}",
                f"Exec={_desktop_entry_value(str(installed_image))}",
                "Icon=application-x-executable",
                "Terminal=false",
                "Categories=Utility;",
                "X-AppManager-Installed-AppImage=true",
                f"X-AppManager-AppImage-Path={installed_image}",
                f"X-AppManager-Source-URI={resolved_source.as_uri()}",
                "",
            ]
        )
        temp_desktop = desktop_dir / f".{desktop_file.name}.part"
        try:
            with temp_desktop.open("w", encoding="utf-8") as launcher_file:
                launcher_file.write(desktop_content)
                launcher_file.flush()
                os.fsync(launcher_file.fileno())
            os.replace(temp_desktop, desktop_file)
        except OSError:
            temp_desktop.unlink(missing_ok=True)
            raise
        desktop_file.chmod(0o644)
    except OSError as error:
        try:
            installed_image.unlink(missing_ok=True)
            desktop_file.unlink(missing_ok=True)
        except OSError:
            pass
        return AppImageInstallResult(
            APPIMAGE_STATUS_FAILED, f"Could not install AppImage {source.name}: {error}"
        )

    message = (
        f"Installed {display_name} for the current user.\n"
        f"AppImage copy: {installed_image}\n"
        f"Launcher: {desktop_file}\n"
        "The launcher uses a generic icon and a name derived from the file name."
    )
    _log_action(f"APPIMAGE_INSTALL_SUCCESS source={source} installed={installed_image}")
    if delete_source:
        message = _maybe_delete_source_file(source, True, message)
    return AppImageInstallResult(APPIMAGE_STATUS_INSTALLED, message)


def install_appimage_batch(paths, output_callback=None, delete_source=False):
    """Install multiple AppImages one at a time and report each result."""
    installed = []
    already_installed = []
    failures = []
    source_file_results = []

    for index, path in enumerate(paths, start=1):
        name = Path(path).name
        if output_callback:
            output_callback(f"[{index}/{len(paths)}] Installing {name}…")
        result = install_appimage(path, delete_source=delete_source)
        if result.status == APPIMAGE_STATUS_ALREADY_INSTALLED:
            already_installed.append(name)
            status = "ALREADY INSTALLED"
        elif result.ok:
            installed.append(name)
            status = "INSTALLED"
            if delete_source:
                for line in result.message.splitlines():
                    if (
                        "Moved installation file to Trash" in line
                        or "Could not move installation file to Trash" in line
                    ):
                        source_file_results.append(f"{name}: {line}")
                        break
        else:
            first_line = (
                result.message.splitlines()[0]
                if result.message
                else "Installation failed"
            )
            failures.append(f"{name}: {first_line}")
            status = "FAILED"
        if output_callback:
            output_callback(f"[{index}/{len(paths)}] {status} {name}")

    lines = [
        f"Installed ({len(installed)}): " + (", ".join(installed) if installed else "none"),
        f"Already installed ({len(already_installed)}): "
        + (", ".join(already_installed) if already_installed else "none"),
        f"Failed ({len(failures)}): " + ("; ".join(failures) if failures else "none"),
    ]
    summary = "\n".join(lines)
    if source_file_results:
        summary += "\n\nSource file cleanup:\n" + "\n".join(source_file_results[:20])
    return not failures, summary, len(installed) + len(already_installed)
