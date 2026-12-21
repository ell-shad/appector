"""Inventory backup: a portable snapshot of the app list, settings and marks.

Roadmap §6.1 / R1 §9: one versioned JSON document holding the app rows, the
restorable settings and the staged marks — enough to recreate a machine's
application set and Appector's own behaviour, without copying a single binary
payload. AppImage rows keep their local path as a *pointer*; the file itself
is never part of a backup.

A backup file is untrusted input: :func:`load_backup` gates on ``kind`` and
``schema``, caps the size, refuses symlinks and non-regular files, and
re-validates every ``apps[]`` entry with the same id rules the privileged
helper enforces for a request. It never reaches root, but it gets the same
treatment as something that would — an inventory file is exactly the kind of
attacker-shaped input that gets past a naive ``json.load``.

No secrets are stored: Appector keeps none (settings are preferences, marks
are ``manager::package_id`` keys). The activity log is deliberately *not*
part of a backup — it is a local audit trail, not state to carry around.
"""

import gzip
import json
import os
import platform
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path

from . import __version__
from .policy import FLATPAK_APP_ID_RE, SAFE_PACKAGE_ID_RE, SNAP_NAME_RE
from .settings import RESTOREABLE

BACKUP_KIND = "appector-backup"
BACKUP_SCHEMA = 1

# An inventory, not a database: a few thousand app rows is well under a
# megabyte, so anything this large is corrupt, hostile, or not ours.
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024

# Application-data archives (roadmap Phase 6, item 6.4b). Archives are
# tarballs written next to the manifest in a `<name>.data` sidecar
# directory, one per data directory. Limits are per-archive and total so
# a home directory that happens to be mostly cache can never exhaust the
# disk while a backup is being created.
APPDATA_DIR_SUFFIX = ".data"
APPDATA_ARCHIVE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.tar\.gz$")
APPDATA_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
APPDATA_MAX_TOTAL_BYTES = 1024 * 1024 * 1024

# Control characters (tab allowed) would corrupt a dialog, a log line or a
# terminal if echoed back; a package id with a newline is the hostile-entry
# case the roadmap calls out.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_MAX_TEXT = 4096

# An AppImage or Manual id is a local path, not a package name: absolute,
# printable, and bounded. It is only ever used as a pointer (copy the file
# if it is still there, otherwise say so).
_PATH_ID_RE = re.compile(r"^/[^\x00-\x1f]{1,4095}$")

# Every manager a backup may name, with the id rule its ids must obey —
# the same regexes the helper validates requests with (policy.py holds them
# so the two sides cannot drift).
ID_RULES = {
    "APT": SAFE_PACKAGE_ID_RE,
    "Snap": SNAP_NAME_RE,
    "Flatpak": FLATPAK_APP_ID_RE,
    "AppImage": _PATH_ID_RE,
    "Manual": _PATH_ID_RE,
}

# Fields every app row carries, each with the validator its value must pass.
# Unknown fields are dropped on load (forward compatibility: a newer minor
# version may add fields, which must never be fatal); a missing required one
# refuses the file.
def _is_text(value):
    return (
        isinstance(value, str)
        and len(value) <= _MAX_TEXT
        and not _CONTROL_RE.search(value)
    )


def _is_optional_text(value):
    # ``installed_at`` is legitimately null for a file with no mtime story.
    return value is None or _is_text(value)


def _is_bool(value):
    return type(value) is bool


APP_FIELDS = (
    ("manager", _is_text),
    ("package_id", _is_text),
    ("name", _is_text),
    ("version", _is_text),
    ("source", _is_text),
    ("installation", _is_text),
    ("exec_name", _is_text),
    ("is_gui_app", _is_bool),
    ("category", _is_text),
    ("installed_at", _is_optional_text),
    ("update_info", _is_optional_text),
)


class BackupError(ValueError):
    """A backup could not be written or read; the message is user-facing."""


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def _row_value(app, field):
    value = getattr(app, field, None)
    if field == "is_gui_app":
        return bool(value)
    if value is None:
        return ""
    return str(value)


def build_appimage_launchers(apps):
    """Pointers only: name, source URI and installed path — never bytes.

    Only *integrated* AppImages have a launcher (a managed .desktop file),
    and only that file records where the image originally came from; a bare
    file in ~/Applications has nothing to restore beyond itself, which the
    ``apps`` row already says.
    """
    launchers = []
    for app in apps or ():
        if str(getattr(app, "manager", "") or "") != "AppImage":
            continue
        desktop = next(
            (
                str(path)
                for path in getattr(app, "removal_paths", None) or ()
                if str(path).endswith(".desktop")
            ),
            "",
        )
        if not desktop:
            continue
        launchers.append(
            {
                "name": str(getattr(app, "name", "") or ""),
                "source_uri": _read_source_uri(desktop),
                "installed_image": str(getattr(app, "package_id", "") or ""),
            }
        )
    return launchers


def _read_source_uri(desktop_path):
    """Read ``X-AppManager-Source-URI`` from a managed launcher, if any."""
    try:
        content = Path(desktop_path).read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return ""
    for line in content.splitlines():
        if line.startswith("X-AppManager-Source-URI="):
            return line.partition("=")[2].strip()
    return ""


def _deb_arch(machine):
    # Ubuntu's own names, so the field compares with /etc/dpkg/arch.
    known = {
        "x86_64": "amd64",
        "aarch64": "arm64",
        "armv7l": "armhf",
        "i386": "i386",
        "i686": "i386",
        "ppc64le": "ppc64el",
    }
    return known.get(machine, machine or "unknown")


def host_info():
    """``{os_release_id, arch}`` for the restore side's compatibility note."""
    os_release_id = ""
    try:
        for line in Path("/etc/os-release").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            key, _, value = line.partition("=")
            if key == "ID":
                os_release_id = value.strip().strip("\"'")
                break
    except OSError:
        pass
    if not os_release_id:
        os_release_id = platform.system().lower()
    return {"os_release_id": os_release_id, "arch": _deb_arch(platform.machine())}


def restoreable_settings(values):
    """The RESTOREABLE subset of a settings dict — caches never travel."""
    values = values or {}
    return {key: values[key] for key in RESTOREABLE if key in values}


def build_backup(
    apps,
    settings_values=None,
    marks=(),
    appimage_launchers=None,
    app_data=None,
    now=None,
):
    """Build the manifest from rows already on screen (no rescan, R1 §9.4).

    ``Leftover`` rows are residual configuration, not installed
    applications, and duplicates (same manager + id) collapse to one row.
    """
    rows = []
    seen = set()
    for app in apps or ():
        manager = str(getattr(app, "manager", "") or "")
        if manager == "Leftover":
            continue
        row = {field: _row_value(app, field) for field, _ in APP_FIELDS}
        if not row["package_id"]:
            continue
        key = (row["manager"], row["package_id"])
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)

    if appimage_launchers is None:
        appimage_launchers = build_appimage_launchers(apps)

    moment = now or datetime.now().astimezone()
    return {
        "schema": BACKUP_SCHEMA,
        "kind": BACKUP_KIND,
        "created_at": moment.isoformat(timespec="seconds"),
        "appector_version": __version__,
        "host": host_info(),
        "settings": restoreable_settings(settings_values),
        "marks": sorted({str(mark) for mark in marks or () if str(mark)}),
        "apps": rows,
        "appimage_launchers": list(appimage_launchers or []),
        "app_data": list(app_data or []),
    }


def backup_default_name(today=None):
    """``appector-backup-YYYYMMDD.json`` — dated, so copies never clash."""
    day = today or datetime.now().astimezone()
    return f"appector-backup-{day.strftime('%Y%m%d')}.json"


def write_backup(path, payload):
    """Write the manifest to a user-chosen path, atomically, mode 0600.

    Same shape as ``export.write_app_export``: a temporary file *in the
    destination directory* (so the rename cannot cross filesystems), opened
    with O_EXCL and fchmod 0600, then ``os.replace`` — a pre-existing
    symlink at the destination is replaced, never followed. A ``.gz``
    destination is gzipped; the bytes stay plain JSON otherwise.
    """
    if not isinstance(payload, dict):
        raise BackupError("There is nothing to back up.")
    destination = Path(path)
    if not destination.name:
        raise BackupError("Choose a file name for the backup.")
    try:
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
    except (TypeError, ValueError) as error:
        raise BackupError(f"The backup could not be encoded: {error}") from error
    if destination.suffix == ".gz":
        data = gzip.compress(data, mtime=0)

    parent = destination.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{destination.name}.", dir=str(parent)
        )
    except OSError as error:
        raise BackupError(f"Could not create the backup file: {error}") from error
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            descriptor = None
            output.write(data)
        os.replace(temporary, destination)
        temporary = None
        os.chmod(destination, 0o600)
    except OSError as error:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise BackupError(f"Could not write the backup: {error}") from error
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Load (untrusted input)
# ---------------------------------------------------------------------------


def _read_regular(path):
    """Read a backup as bytes: regular file only, no symlink, size capped."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise BackupError(f"Could not open the backup: {error}") from error
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise BackupError("The backup is not a regular file.")
        if status.st_size > MAX_BACKUP_BYTES:
            raise BackupError(
                "The backup is larger than a backup should ever be."
            )
        chunks = []
        remaining = MAX_BACKUP_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def _validate_app_entry(entry):
    if not isinstance(entry, dict):
        raise BackupError("The backup contains an unreadable application entry.")
    row = {}
    for field, validator in APP_FIELDS:
        if field not in entry:
            if field == "update_info":
                row[field] = ""
                continue
            raise BackupError(
                f"The backup is missing the {field!r} field of an application entry."
            )
        value = entry[field]
        if not validator(value):
            shown = value if isinstance(value, str) else type(value).__name__
            raise BackupError(
                f"The backup contains an invalid {field!r} value: "
                f"{str(shown)[:120]!r}."
            )
        row[field] = "" if value is None else value

    manager = row["manager"]
    rule = ID_RULES.get(manager)
    if rule is None:
        raise BackupError(
            f"The backup names a package source Appector does not know: "
            f"{manager[:120]!r}."
        )
    if not rule.match(row["package_id"]):
        raise BackupError(
            f"The backup's {manager} entry has an unusable package id: "
            f"{row['package_id'][:120]!r}."
        )
    if not row["name"]:
        raise BackupError("The backup contains an application without a name.")
    return row


def validate_backup(data):
    """Gate + normalize a decoded backup. Raises :class:`BackupError`.

    ``schema`` gates everything: an unknown version is refused outright
    rather than half-applied, while *extra* fields from a newer minor
    version are ignored and never fatal (roadmap §6.1).
    """
    if not isinstance(data, dict):
        raise BackupError("The file is not an Appector backup.")
    if data.get("kind") != BACKUP_KIND:
        raise BackupError("The file is not an Appector backup.")
    schema = data.get("schema")
    if type(schema) is not int or schema != BACKUP_SCHEMA:
        raise BackupError(
            f"This backup uses schema {schema!r}, which Appector "
            f"{__version__} does not understand (it reads {BACKUP_SCHEMA})."
        )

    apps = data.get("apps")
    if not isinstance(apps, list):
        raise BackupError("The backup does not contain an application list.")
    normalized = []
    seen = set()
    for entry in apps:
        row = _validate_app_entry(entry)
        key = (row["manager"], row["package_id"])
        if key in seen:
            continue  # duplicates collapse; the first row wins
        seen.add(key)
        normalized.append(row)

    marks = data.get("marks", [])
    if not isinstance(marks, list) or any(
        not isinstance(mark, str) or len(mark) > _MAX_TEXT for mark in marks
    ):
        raise BackupError("The backup's marks list is unreadable.")

    settings_values = data.get("settings", {})
    if not isinstance(settings_values, dict):
        raise BackupError("The backup's settings block is unreadable.")

    host = data.get("host", {})
    if not isinstance(host, dict) or set(host) - {"os_release_id", "arch"}:
        raise BackupError("The backup's host block is unreadable.")
    for key in ("os_release_id", "arch"):
        if not _is_optional_text(host.get(key, "")):
            raise BackupError("The backup's host block is unreadable.")

    created_at = data.get("created_at", "")
    if not _is_optional_text(created_at):
        raise BackupError("The backup's creation time is unreadable.")
    version = data.get("appector_version", "")
    if not _is_optional_text(version):
        raise BackupError("The backup's Appector version is unreadable.")

    launchers = data.get("appimage_launchers", [])
    if not isinstance(launchers, list):
        raise BackupError("The backup's AppImage list is unreadable.")
    normalized_launchers = []
    for entry in launchers:
        if not isinstance(entry, dict):
            raise BackupError("The backup contains an unreadable AppImage entry.")
        record = {}
        for field in ("name", "source_uri", "installed_image"):
            value = entry.get(field, "")
            if not _is_text(value):
                raise BackupError(
                    f"The backup contains an invalid {field!r} value in an "
                    "AppImage entry."
                )
            record[field] = value
        normalized_launchers.append(record)

    # App data entries: the directories this backup archived for a later
    # restore (Layer 2, roadmap Phase 6, item 6.4b).
    app_data = data.get("app_data", [])
    if not isinstance(app_data, list):
        raise BackupError("The backup's app data list is unreadable.")
    normalized_app_data = []
    seen_archives = set()
    for entry in app_data:
        if not isinstance(entry, dict):
            raise BackupError("The backup contains an unreadable app data entry.")
        record = {}
        for field in ("name", "manager", "package_id", "path", "source"):
            value = entry.get(field, "")
            if not _is_text(value):
                raise BackupError(
                    f"The backup contains an invalid {field!r} value in an "
                    "app data entry."
                )
            record[field] = value

        # Snap has no installation column; its records carry no scope.
        scope = entry.get("scope")
        if scope is not None and not _is_text(scope):
            raise BackupError(
                "The backup contains an invalid 'scope' value in an app "
                "data entry."
            )
        record["scope"] = scope

        size = entry.get("size", 0)
        if type(size) is not int or size < 0:
            raise BackupError(
                "The backup contains an invalid 'size' value in an app "
                "data entry."
            )
        record["size"] = size

        exclude_caches = entry.get("exclude_caches")
        if type(exclude_caches) is not bool:
            raise BackupError(
                "The backup contains an invalid 'exclude_caches' value in "
                "an app data entry."
            )
        record["exclude_caches"] = exclude_caches

        # The archive is a plain file name inside the manifest's own
        # `<name>.data` sidecar directory: no separators, no traversal.
        archive = entry.get("archive", "")
        if archive:
            if not isinstance(archive, str) or not APPDATA_ARCHIVE_RE.match(archive):
                raise BackupError(
                    "The backup contains an invalid archive name in an app "
                    "data entry."
                )
            if archive in seen_archives:
                raise BackupError(
                    "The backup contains a duplicate app data archive."
                )
            seen_archives.add(archive)
        record["archive"] = archive

        # Why an entry is present without bytes (too large, unreadable…).
        note = entry.get("note", "")
        if note and (not _is_text(note) or len(note) > 512):
            raise BackupError(
                "The backup contains an invalid 'note' value in an app "
                "data entry."
            )
        record["note"] = note

        normalized_app_data.append(record)

    # Rebuilt key by key: unknown fields from a newer minor version are
    # dropped here rather than carried forward into a shape this build
    # cannot describe.
    return {
        "schema": BACKUP_SCHEMA,
        "kind": BACKUP_KIND,
        "created_at": created_at,
        "appector_version": version,
        "host": host,
        "settings": restoreable_settings(settings_values),
        "marks": sorted(set(mark for mark in marks if mark)),
        "apps": normalized,
        "appimage_launchers": normalized_launchers,
        "app_data": normalized_app_data,
    }


def appdata_sidecar_dir(backup_path):
    """The ``<name>.data`` directory that holds a backup's archives."""
    return Path(f"{Path(backup_path)}{APPDATA_DIR_SUFFIX}")


def archive_app_data(records, backup_path, *, max_archive_bytes=None,
                     max_total_bytes=None):
    """Archive each app-data record's directory into the sidecar.

    Mutates ``records`` in place: entries whose directory exists and fits
    within the size caps gain an ``archive`` file name; entries that are
    missing, cache-only, unreadable or too large gain a ``note`` and stay
    without bytes. Nothing is ever overwritten in the *directory* — only
    the sidecar is written, and only for the names the manifest carries.

    Returns ``(records, warnings)``.
    """
    import tarfile

    max_archive_bytes = (
        APPDATA_MAX_ARCHIVE_BYTES if max_archive_bytes is None
        else max_archive_bytes
    )
    max_total_bytes = (
        APPDATA_MAX_TOTAL_BYTES if max_total_bytes is None
        else max_total_bytes
    )

    sidecar = appdata_sidecar_dir(backup_path)
    warnings = []
    total = 0

    for record in records:
        record["archive"] = ""
        record["note"] = ""
        source = Path(str(record.get("path") or ""))
        name = str(record.get("name") or record.get("package_id") or "app data")

        if not str(record.get("path") or ""):
            record["note"] = "no directory was recorded"
            continue
        if not source.is_dir():
            record["note"] = f"the directory no longer exists ({source})"
            continue
        size = int(record.get("size") or 0)
        if size > max_archive_bytes:
            record["note"] = (
                f"too large to archive ({size} bytes > {max_archive_bytes})"
            )
            warnings.append(f"{name}: {record['note']}")
            continue
        if total + size > max_total_bytes:
            record["note"] = (
                "the backup's data budget is used up by other applications"
            )
            warnings.append(f"{name}: {record['note']}")
            continue

        archive_name = _archive_name_for(record)
        try:
            sidecar.mkdir(parents=True, exist_ok=True, mode=0o700)
            archive_path = sidecar / archive_name
            temporary = archive_path.with_suffix(".tmp")
            with tarfile.open(temporary, "w:gz") as tar:
                tar.add(source, arcname=".", filter=_appdata_tar_filter(record))
            os.replace(temporary, archive_path)
        except (OSError, tarfile.TarError) as error:
            try:
                temporary.unlink()
            except OSError:
                pass
            record["note"] = f"could not be archived: {error}"
            warnings.append(f"{name}: {record['note']}")
            continue

        record["archive"] = archive_name
        total += size

    return records, warnings


def _archive_name_for(record):
    """Deterministic, sidecar-safe file name for one record."""
    manager = str(record.get("manager") or "app")
    package_id = str(record.get("package_id") or "data")
    stem = f"{manager}-{package_id}"
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem)[:120] or "app"
    return f"{stem}.tar.gz"


def _appdata_tar_filter(record):
    """tarfile add-filter: skip cache directories when requested."""
    exclude = (
        set(_BACKUP_EXCLUDE_DIR_NAMES)
        if record.get("exclude_caches", True)
        else set()
    )

    def _filter(tarinfo):
        if exclude:
            parts = tarinfo.name.split("/")
            for part in parts:
                if part.lower() in exclude:
                    return None
        return tarinfo

    return _filter


# Kept in sync with ``scanners._BACKUP_EXCLUDE_DIRS`` — duplicated here so
# that backup.py stays importable without the scanner module (it is used by
# the root-side helper, which must not import the UI stack).
_BACKUP_EXCLUDE_DIR_NAMES = {
    "cache",
    ".cache",
    "tmp",
    ".tmp",
    "runtime",
    "logs",
    "log",
    "mesa_shader_cache",
    "webkitgtk",
}


def extract_app_data(archive_path, destination):
    """Extract one app-data archive into *destination*.

    Refuses to touch a destination that already exists and is not empty:
    conflict handling (merge / overwrite / choose) is a later roadmap item,
    so an existing directory is never destroyed silently. Extraction is
    unprivileged — app data lives in the user's home — and uses Python's
    hardened ``data`` filter, which rejects absolute paths, traversal,
    and anything outside the archive's root.

    Returns ``(ok, message)``.
    """
    import tarfile

    archive = Path(archive_path)
    dest = Path(destination)

    if not archive.is_file():
        return False, f"the archive {archive.name} is missing"
    if dest.exists() and any(dest.iterdir()):
        return True, "already present; left untouched"

    try:
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "r:gz") as tar:
            # Fail closed on anything that is not a plain relative path:
            # the archives Appector writes never contain absolute paths or
            # traversal, so a backup carrying them is not ours to unpack.
            for member in tar.getmembers():
                parts = member.name.replace("\\", "/").split("/")
                if member.name.startswith(("/", "\\")) or ".." in parts:
                    return False, (
                        f"the archive contains an unsafe path: {member.name}"
                    )
            tar.extractall(dest, filter="data")
    except (OSError, tarfile.TarError) as error:
        return False, f"could not be unpacked: {error}"
    return True, f"restored to {dest}"


def load_backup(path):
    """Read and validate a backup file. Raises :class:`BackupError`."""
    raw = _read_regular(path)
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError as error:
            raise BackupError("The backup could not be decompressed.") from error
        if len(raw) > MAX_DECOMPRESSED_BYTES:
            raise BackupError(
                "The backup expands to more than a backup should ever be."
            )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BackupError("The file is not valid JSON, so it is not a backup.") from error
    return validate_backup(data)


# ---------------------------------------------------------------------------
# Classify against a live scan (restore planning, roadmap §6.3 step 2)
# ---------------------------------------------------------------------------


def _key(app) -> str:
    """The canonical ``manager::package_id`` key (same shape as actions.app_key)."""
    manager = str(getattr(app, "manager", "") or "")
    package_id = str(getattr(app, "package_id", "") or "")
    return f"{manager}::{package_id}"


def appimage_sources(entries, launchers=()):
    """Resolve AppImage entries to existing local files — never a download.

    Prefers the installed path; falls back to the launcher's recorded
    ``file://`` source URI when the installed copy is gone. Entries with
    no surviving local file come back in the second list (roadmap §6.3:
    re-copy only if the local file still exists — a backup never fetches
    binaries).
    """
    source_by_image = {
        str(launcher.get("installed_image") or ""): str(
            launcher.get("source_uri") or ""
        )
        for launcher in launchers or ()
    }
    sources = []
    unresolved = []
    for entry in entries:
        installed = str(entry.get("package_id") or "")
        candidates = [installed]
        uri = source_by_image.get(installed, "")
        if uri.startswith("file://"):
            candidates.append(uri[len("file://"):])
        source = next(
            (path for path in candidates if path and Path(path).is_file()), None
        )
        if source is None:
            unresolved.append(entry)
        else:
            sources.append((entry, source))
    return sources, unresolved


def classify_against_live(backup_apps, live_apps, source_status=(), launchers=()):
    """Sort backed-up entries into ``installed`` / ``missing`` / ``unavailable``.

    ``unavailable`` means this host *cannot* restore the entry right now:
    its package source's tool is not installed, a Manual app has no source
    at all, or an AppImage has no surviving local file (a backup never
    downloads a replacement — R1 §9.5). Entries that could be installed
    but are not present are ``missing``; those are what the restore dialog
    offers.
    """
    live_keys = {_key(app) for app in live_apps or ()}
    missing_tools = {
        source
        for source, status, _message in source_status or ()
        if status == "tool-missing"
    }

    buckets = {"installed": [], "missing": [], "unavailable": []}
    for entry in backup_apps or ():
        manager = entry["manager"]
        key = f"{manager}::{entry['package_id']}"
        if key in live_keys:
            buckets["installed"].append(entry)
            continue
        reason = ""
        if manager in missing_tools:
            reason = f"{manager} is not available on this machine."
        elif manager == "Manual":
            reason = "Manually installed apps have no package source."
        elif manager == "AppImage":
            _sources, unresolved = appimage_sources([entry], launchers)
            if unresolved:
                reason = (
                    "The AppImage file is no longer at its recorded path "
                    "and no local copy remains."
                )
        if reason:
            buckets["unavailable"].append({**entry, "reason": reason})
        else:
            buckets["missing"].append(entry)
    return buckets


def host_warnings(backup, current=None):
    """Compatibility notes when a backup was taken on a different machine."""
    recorded = backup.get("host") if isinstance(backup, dict) else None
    if not isinstance(recorded, dict):
        return []
    now = current or host_info()
    warnings = []
    recorded_arch = str(recorded.get("arch") or "")
    if recorded_arch and recorded_arch != now["arch"]:
        warnings.append(
            f"Built for {recorded_arch}; this machine is {now['arch']}."
        )
    recorded_os = str(recorded.get("os_release_id") or "")
    if recorded_os and recorded_os != now["os_release_id"]:
        warnings.append(
            f"Built on {recorded_os}; this machine runs "
            f"{now['os_release_id']}."
        )
    return warnings
