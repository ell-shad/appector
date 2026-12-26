"""App-level settings (auto-check toggles), persisted privately like ``ui.json``.

Owns ``~/.local/state/appector/settings.json``: the path, the defaults, the
tolerant load and the single writer. It deliberately lives in the state
directory rather than in ``ui.json`` — preferences are not transient window
state, and the backup (roadmap phase 4) restores settings on its own — and
it has no GSettings dependency, consistent with the rest of the file-based
state (roadmap §3).

Both auto-check toggles default to **on** (roadmap 13.8): a startup check
is expected behaviour. The ``*_set`` keys record an explicit user choice so
a legacy opt-in-default file can be migrated once without overriding a
deliberate opt-out.

The load is defensive in the same way ``UiState.load_ui_state`` is: a
missing, corrupt, symlinked or hand-edited file falls back to ``DEFAULTS``
instead of failing, and values that do not match the schema are dropped one
key at a time so a typo cannot send the scheduler a nonsense delay.
"""

import json
import logging
import os
import stat

from . import paths
from ._proc import _log_action

logger = logging.getLogger(__name__)

SETTINGS_FILE_NAME = "settings.json"

# The schema version this build writes. A file carrying any other schema is
# ignored wholesale: applying a future version's keys by halves is worse
# than falling back to the defaults this build knows how to honour.
SCHEMA = 1

# The background check's lifecycle, persisted so the badge and the
# "last checked" line survive a restart (roadmap phase 2, R4 §5.1 step 4).
UPDATE_STATUSES = (
    "not_checked",  # no background check has run yet
    "checking",  # a run is in flight
    "up_to_date",  # last run succeeded with no updates
    "updates_available",  # last run succeeded and found updates
    "partial",  # some sources answered, some failed or were skipped
    "failed",  # no source answered
)

# Per-source statuses inside ``app_update_sources``.
SOURCE_STATUSES = ("ok", "error", "skipped", "missing")

DEFAULTS = {
    "schema": SCHEMA,
    # Both background checks are on by default (roadmap 13.8): a startup
    # check is expected behaviour, not a silent network surprise. The two
    # *_set keys record an explicit user choice so a schema-1 file that
    # still carries the old opt-in default can be migrated once instead of
    # fighting the new default forever.
    "auto_check_app_updates": True,  # installed apps, silent
    "auto_check_self_updates": True,  # Appector itself
    "auto_check_app_updates_set": False,  # user explicitly chose the app toggle
    "auto_check_self_updates_set": False,  # user explicitly chose the self toggle
    "auto_check_opt_in_shown": False,  # one-time notice was shown
    "auto_check_interval_hours": 24,  # minimum gap between checks
    "last_app_update_check": 0.0,  # unix timestamps
    "last_self_update_check": 0.0,
    "last_backup": 0.0,  # when an inventory backup was last written
    "available_self_update": None,  # {"version": ..., "url": ...} cache
    # GitHub's ETag for the background self check (roadmap 5.3): an empty
    # string means "no conditional request yet".
    "self_update_etag": "",
    "pending_app_updates": 0,  # count shown in the subtitle
    # Background-check status model (phase 2).
    "app_update_status": "not_checked",
    "app_update_last_checked_at": 0.0,
    "app_update_last_success_at": 0.0,
    "app_update_ids": [],  # last seen "manager:id" set (change detection)
    "app_update_sources": [],  # [{"source", "count", "status"}, …]
    # Auto-scheduled backups (roadmap Phase 6, item 4): off by default,
    # opt-in (unlike the background update check, on by default since 13.8).
    "auto_backup": False,  # enable scheduled inventory backups
    "auto_backup_interval_hours": 24,  # minimum gap between scheduled backups
    "auto_backup_keep": 10,  # how many scheduled backups to retain
    "auto_backup_dir": "",  # destination directory; empty = state_dir/auto-backups
    "last_auto_backup": 0.0,  # unix timestamp of last scheduled backup
    # Cleanup preferences (roadmap §13.3/§13.5): the keep list is only
    # ever *read* by user-scoped cleaners — it can only narrow what a rule
    # deletes, never widen it — and system rules never see it at all,
    # because the root helper accepts a rule id and no path.
    "cleanup_keep_paths": [],  # absolute paths user rules must preserve
    "cleanup_min_age_hours": 0,  # 0 = each rule's own age cutoff
    "auto_clean_leftovers": False,  # auto-remove app leftovers after uninstall
}

# The subset a backup may carry and a restore may write back (roadmap
# §6.1): preferences the user chose, never caches, timestamps or counters —
# those describe *this* machine's last check and would be wrong, or
# actively misleading, somewhere else. The schema key is never restorable
# either: a backup must not be able to rewrite the settings format.
RESTOREABLE = (
    "auto_check_app_updates",
    "auto_check_opt_in_shown",
    "auto_check_self_updates",
    "auto_check_interval_hours",
    # Cleanup preferences are user choices, not caches: a backup that
    # dropped them would silently revert how cleanup behaves on restore.
    "cleanup_min_age_hours",
    "cleanup_keep_paths",
    "auto_clean_leftovers",
)


def _is_bool(value):
    return type(value) is bool


def _is_interval(value):
    # type(x) is int, not isinstance: a stored ``true`` must not pass as 1.
    return type(value) is int and 1 <= value <= 24 * 30


def _is_timestamp(value):
    return type(value) in (int, float) and value >= 0


def _is_keep_paths(value):
    """An absolute-path keep list: bounded, every entry an absolute path."""
    if type(value) is not list or len(value) > 256:
        return False
    return all(
        type(item) is str and item.startswith("/") and len(item) <= 4096
        for item in value
    )


def _is_age_hours(value):
    """A whole-hour age threshold: 0 means each rule's own cutoff."""
    return type(value) is int and 0 <= value <= 10 * 365 * 24


def _is_update_cache(value):
    if value is None:
        return True
    if type(value) is not dict or set(value) - {"version", "url"}:
        return False
    return all(type(item) is str for item in value.values())


def _is_count(value):
    return type(value) is int and 0 <= value <= 10**6


def _is_etag(value):
    """A cached HTTP ETag: a bounded string, or nothing at all."""
    return type(value) is str and len(value) <= 512


def _is_optional_text(value):
    """None or a bounded string (for optional directory paths)."""
    return value is None or (type(value) is str and len(value) <= 4096)


def _is_status(value):
    return type(value) is str and value in UPDATE_STATUSES


def _is_id_list(value):
    """The last seen update ids: bounded, all strings, JSON-safe."""
    if type(value) is not list or len(value) > 5000:
        return False
    return all(type(item) is str and len(item) <= 512 for item in value)


def _is_source_results(value):
    """Per-source results: bounded, exact shape, known statuses."""
    if type(value) is not list or len(value) > 32:
        return False
    for item in value:
        if type(item) is not dict or set(item) != {"source", "count", "status"}:
            return False
        if type(item["source"]) is not str or len(item["source"]) > 100:
            return False
        if type(item["count"]) is not int or not 0 <= item["count"] <= 10**6:
            return False
        if item["status"] not in SOURCE_STATUSES:
            return False
    return True


# Which values each setting may take. Anything else is dropped with the
# default kept (or, for an unrecognised schema, the whole file is ignored).
_VALIDATORS = {
    "schema": lambda value: type(value) is int and value == SCHEMA,
    "auto_check_app_updates": _is_bool,
    "auto_check_self_updates": _is_bool,
    "auto_check_app_updates_set": _is_bool,
    "auto_check_self_updates_set": _is_bool,
    "auto_check_opt_in_shown": _is_bool,
    "auto_check_interval_hours": _is_interval,
    "last_app_update_check": _is_timestamp,
    "last_self_update_check": _is_timestamp,
    "last_backup": _is_timestamp,
    "available_self_update": _is_update_cache,
    "self_update_etag": _is_etag,
    "pending_app_updates": _is_count,
    "app_update_status": _is_status,
    "app_update_last_checked_at": _is_timestamp,
    "app_update_last_success_at": _is_timestamp,
    "app_update_ids": _is_id_list,
    "app_update_sources": _is_source_results,
    # Auto-scheduled backup settings.
    "auto_backup": _is_bool,
    "auto_backup_interval_hours": _is_interval,
    "auto_backup_keep": _is_count,
    "auto_backup_dir": _is_optional_text,
    "last_auto_backup": _is_timestamp,
    # Cleanup preferences: a keep list of absolute paths (it only ever
    # narrows a rule), an age threshold in whole hours, and the auto-clean
    # toggle for leftovers after uninstall.
    "cleanup_keep_paths": _is_keep_paths,
    "cleanup_min_age_hours": _is_age_hours,
    "auto_clean_leftovers": _is_bool,
}


def settings_path():
    """Where the settings live: the XDG state directory, not ``ui.json``."""
    return paths.state_dir() / SETTINGS_FILE_NAME


def load():
    """The settings, merged over ``DEFAULTS``; never raises on a bad file."""
    merged = dict(DEFAULTS)
    try:
        path = settings_path()
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            # S-08: refuse to read through a planted symlink.
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                # A directory or a device node at the path is not settings.
                logger.warning("%s is not a regular file; using defaults", path)
                return merged
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = None  # ownership transferred to the file object
                # S-11: a settings file is tiny; cap the read so a hostile
                # or accidental huge file cannot exhaust memory.
                raw = handle.read(1 << 20)
        finally:
            if descriptor is not None:
                os.close(descriptor)
    except FileNotFoundError:
        return merged
    except OSError as error:
        logger.warning("settings.json unreadable (%s); using defaults", error)
        return merged

    try:
        stored = json.loads(raw)
    except ValueError as error:
        logger.warning("settings.json is not valid JSON (%s); using defaults", error)
        return merged

    if not isinstance(stored, dict):
        logger.warning("settings.json is not an object; using defaults")
        return merged
    if stored.get("schema") != SCHEMA:
        logger.warning(
            "settings.json has schema %r, expected %r; using defaults",
            stored.get("schema"),
            SCHEMA,
        )
        return merged

    for key, value in stored.items():
        if key not in DEFAULTS:
            logger.warning("settings.json: dropping unknown key %r", key)
            continue
        if not _VALIDATORS[key](value):
            logger.warning("settings.json: dropping invalid %r (value %r)", key, value)
            continue
        merged[key] = value

    # One-time migration from the old opt-in defaults (roadmap 13.8): a
    # schema-1 file that never recorded an explicit choice gets the new
    # default-on behaviour. A file that *does* carry an explicit opt-out
    # (the *_set keys) keeps the user's decision.
    if stored.get("schema") == SCHEMA:
        for toggle, marker in (
            ("auto_check_app_updates", "auto_check_app_updates_set"),
            ("auto_check_self_updates", "auto_check_self_updates_set"),
        ):
            if (
                type(stored.get(toggle)) is bool
                and stored[toggle] is False
                and not stored.get(marker)
            ):
                merged[toggle] = True
    return merged


def save(settings):
    """Persist *settings*, keeping only known keys with valid values."""
    clean = {}
    for key, default in DEFAULTS.items():
        value = settings.get(key, default) if isinstance(settings, dict) else default
        if not _VALIDATORS[key](value):
            logger.warning("settings: refusing to store invalid %r (value %r)", key, value)
            value = default
        clean[key] = value
    paths.write_private_json(settings_path(), clean)


# The process-wide settings: the window, the Settings dialog, the app's
# one-time notice and (phase 2) the background scheduler must all read and
# write the same dict, so it is loaded once and shared.
_current = None


def current():
    """The process-wide settings, loaded on first use."""
    global _current
    if _current is None:
        _current = load()
    return _current


def update(**values):
    """Apply *values* to the process-wide settings and persist them.

    A failed write is logged instead of raised: the callers are UI
    callbacks (a toggle in the dialog, the one-time notice) where an
    exception would interrupt the interaction, and the in-memory values
    are already current for the rest of the session. This mirrors how
    ``UiState.save_ui_state`` reports a failure — an audit line, never a
    traceback in the user's face.
    """
    store = current()
    store.update(values)
    # Writing a toggle through the API is an explicit user choice: record
    # it so the schema-1 migration above never flips it back on later.
    if "auto_check_app_updates" in values:
        store["auto_check_app_updates_set"] = True
    if "auto_check_self_updates" in values:
        store["auto_check_self_updates_set"] = True
    try:
        save(store)
    except OSError as error:
        _log_action(f"SETTINGS_SAVE_FAILED error={error}")
    return store


def reset():
    """Drop the cached settings so the next ``current()`` re-reads the file."""
    global _current
    _current = None


def valid_restore(values):
    """The RESTOREABLE keys from *values* that pass their own validator.

    A backup file is untrusted input: dropping an invalid value (and
    keeping the current one) mirrors what ``load`` does with a corrupt
    settings.json, and keeps ``update`` — which trusts its caller — from
    putting an unvalidated keep list or age into the live session.
    """
    values = values or {}
    return {
        key: values[key]
        for key in RESTOREABLE
        if key in values and _VALIDATORS[key](values[key])
    }
