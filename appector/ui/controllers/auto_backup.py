"""Auto-scheduled inventory backups (roadmap Phase 6, item 4).

Mirrors ``AutoUpdateController``: a GLib timer fires at the configured
interval, builds a versioned inventory manifest the same way the user's
manual ``Create backup…`` does, writes it to the auto-backup directory,
and applies retention (keep N most recent, prune older). Everything runs
off the main loop via ``run_async``; nothing privileged, nothing
interactive, no chooser — the destination directory is chosen once in
Settings and remembered.

A failed write leaves the previous backups intact and tries again at the
next interval; nothing is ever deleted except by the retention policy.
"""

import secrets
import time
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import GLib

from ... import settings
from ..._proc import _log_action
from ...backup import build_backup, write_backup
from ...paths import state_dir
from ..tasks import run_async

# One scheduled backup may span at most this long (file I/O only, but a
# slow disk or network mount can stall).
BUDGET_SECONDS = 60

# A backup that cannot run right now (gate busy) retries in ten minutes.
RETRY_SECONDS = 600

# Extra delay on every arm so installed copies do not all back up at once.
JITTER_SECONDS = 300

# Scheduled backups get their own name family (``appector-auto-backup-…``)
# and a timestamp, not the manual backup's dated name: retention keeps the
# newest N of *these*, and two scheduled backups on the same day must not
# overwrite each other.
AUTO_BACKUP_PREFIX = "appector-auto-backup-"


def auto_backup_name(now=None):
    """``appector-auto-backup-YYYYMMDD-HHMMSS.json`` — timestamped."""
    moment = now or datetime.now().astimezone()
    return (
        f"{AUTO_BACKUP_PREFIX}{moment.strftime('%Y%m%d-%H%M%S')}.json"
    )

# Never race the scan that armed us.
SETTLE_SECONDS = 30

# Default destination when the user has not picked one explicitly.
DEFAULT_BACKUP_DIR_NAME = "auto-backups"


class AutoBackupController:
    """Schedules silent inventory backups and retains the last N."""

    def __init__(self, window):
        self.window = window
        self._source_id = None
        self._in_flight = False
        # A destroyed window must never be called back by a pending timer.
        window.connect("destroy", self._on_window_destroy)

    # -- scheduling -----------------------------------------------------

    def on_scan_complete(self):
        """Arm once the first scan has finished.

        Called from every ``populate_apps``, but only an unarmed
        controller schedules: later scans must not postpone a backup that
        is already due.
        """
        if self._source_id is None:
            self.schedule()

    def schedule(self):
        """(Re)arm the timer from the current settings."""
        if self._in_flight:
            # The finish handler rearms against the fresh settings.
            return
        self.cancel()
        values = settings.current()
        if not values["auto_backup"]:
            # Opt-in default: off means no timer at all.
            return
        due = max(
            0.0,
            values["last_auto_backup"]
            + values["auto_backup_interval_hours"] * 3600
            - time.time(),
        )
        delay = int(due) + SETTLE_SECONDS + secrets.randbelow(JITTER_SECONDS + 1)
        self._source_id = GLib.timeout_add_seconds(delay, self._run)

    def cancel(self):
        """Drop the pending timer, if any."""
        source_id, self._source_id = self._source_id, None
        if source_id is not None:
            GLib.source_remove(source_id)

    def _on_window_destroy(self, *_args):
        self.cancel()

    # -- the backup ------------------------------------------------------

    def _run(self):
        """The timer callback: decide whether this moment may run."""
        self._source_id = None
        values = settings.current()
        if not values["auto_backup"]:
            # The toggle went off while the timer waited.
            return GLib.SOURCE_REMOVE
        if self._in_flight:
            # Single in-flight flag: never two backups at once.
            return GLib.SOURCE_REMOVE
        if self.window.coordinator.flow is not None:
            # CONCUR-1: a live operation owns the machine. Backup creation
            # is read-only, but it reads window state, so retry instead of
            # competing.
            self._source_id = GLib.timeout_add_seconds(RETRY_SECONDS, self._run)
            return GLib.SOURCE_REMOVE
        self._start()
        return GLib.SOURCE_REMOVE

    def _start(self):
        self._in_flight = True
        now = time.time()
        settings.update(last_auto_backup=now)
        run_async(
            lambda: self._backup_worker(),
            on_done=self._finished,
            on_error=self._failed,
            name="auto-backup",
        )

    def _backup_worker(self):
        """Build and write one scheduled backup, then prune retention."""
        values = settings.current()
        apps = list(getattr(self.window, "current_apps", []))
        marks = set(getattr(self.window, "marked_keys", None) or ())

        payload = build_backup(
            apps,
            settings_values=values,
            marks=marks,
        )

        backup_dir = self._backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        name = auto_backup_name()
        path = backup_dir / name
        write_backup(path, payload)

        # Apply retention after every successful write.
        self._prune_retention(backup_dir)

        return path, len(payload["apps"])

    def _backup_dir(self) -> Path:
        """Resolve the destination directory from settings."""
        value = settings.current().get("auto_backup_dir") or ""
        if value:
            return Path(value)
        return state_dir() / DEFAULT_BACKUP_DIR_NAME

    def _prune_retention(self, backup_dir) -> None:
        """Keep only the newest ``auto_backup_keep`` backups."""
        values = settings.current()
        keep = values["auto_backup_keep"]
        if keep <= 0:
            return

        directory = Path(backup_dir)
        backups = sorted(
            (
                p
                for p in directory.iterdir()
                if p.is_file()
                and p.name.startswith(AUTO_BACKUP_PREFIX)
                and p.suffix == ".json"
            ),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in backups[keep:]:
            try:
                old.unlink()
            except OSError:
                pass

    def _finished(self, result):
        self._in_flight = False
        if not isinstance(result, tuple) or len(result) != 2:
            self._failed(RuntimeError(f"unexpected result: {result!r}"))
            return
        path, count = result
        _log_action(
            f"AUTO_BACKUP path={path} apps={count} keep={settings.current().get('auto_backup_keep', 10)}"
        )
        self.window.show_toast(
            f"Scheduled backup saved — {count} app(s) to {path.name}"
        )
        self.schedule()

    def _failed(self, error):
        self._in_flight = False
        # A failed scheduled backup must not nag: only an audit line.
        _log_action(f"AUTO_BACKUP_FAILED error={error}")
        self.schedule()
