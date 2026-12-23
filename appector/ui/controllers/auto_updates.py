"""The background update check for installed apps (roadmap phase 2).

Wires the engine that already exists — ``check_available_updates(
interactive=False)`` never asks polkit, so a background run can never pop
an authentication prompt — to a scheduler that respects the toggles from
the settings store (both default on, roadmap 13.8):

- armed once the **first scan** finishes (never at startup-block) and
  never while another operation holds the CONCUR-1 gate: a busy gate
  retries in ten minutes instead of competing with the live operation;
- a single in-flight flag, a global time budget for the whole pass, a
  small random jitter so installed copies do not all query the package
  managers at the same moment, and no traffic on metered connections;
- results are persisted into the status model in ``settings.json`` so
  the banner and the count survive a restart, and the toast is shown
  only when the *set* of update ids changed — aggregated, never per
  package (R2 step 5, R3 §7.1).

What it deliberately never does: install anything. The banner's Review
button re-runs the interactive check, so the report the user acts on is
always fresh and always consented to.

It also owns the *self*-update check (roadmap 5.2 + 5.3): same toggle,
same interval, same guards, but a worker that first looks for a
newer Appector in the signed APT repository — local, no polkit — and,
when that has no answer, falls back to the GitHub release check. Only
the fallback leg touches the network, only on a link that allows
background traffic, and only with the cached ETag; both outcomes surface
as the one "Appector X is available" banner whose button says "Update"
for the APT route and "Download" for the release-download route.
"""

import secrets
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gio, GLib, Gtk

from ...actions import check_available_updates
from ... import __version__, settings
from ...updater import check_for_update, detect_apt_self_update
from ..tasks import run_async

# One background check may span at most this long across all sources.
# The per-command timeouts bound a single command, not the whole pass, so
# without this a slow Flatpak remote could stall the run for minutes
# (R4 §4.3); on expiry the report comes back partial with a timestamp.
BUDGET_SECONDS = 150

# A check that cannot run right now (gate busy, metered link) tries again
# in ten minutes instead of waiting out the full interval.
RETRY_SECONDS = 600

# Extra delay on every arm so installed copies do not all query the
# package managers at the same moment (R4 §5.1 step 2).
JITTER_SECONDS = 300

# Never race the scan that armed us.
SETTLE_SECONDS = 30

# A first-ever check (or one that has never run) should happen shortly
# after the first scan instead of waiting out the full settle+jitter delay:
# users expect a startup check to be visible without opening the menu
# (roadmap 13.8). Subsequent checks keep the interval and the full jitter.
FIRST_CHECK_DELAY_SECONDS = 10
FIRST_CHECK_JITTER_SECONDS = 5

# Managers execute_available_updates() can actually update. Anything else
# in a persisted report is stale metadata, not a selectable update.
SUPPORTED_UPDATE_MANAGERS = frozenset({"APT", "Flatpak", "Snap"})


class AutoUpdateController:
    """Schedules silent update checks and persists their outcome."""

    def __init__(self, window):
        self.window = window
        self._source_id = None
        self._in_flight = False
        # The self-update check (5.2) has its own timer and flag: the
        # two checks share the toggle and interval but never block
        # each other.
        self._self_source_id = None
        self._self_in_flight = False
        # A destroyed window must never be called back by a pending timer.
        window.connect("destroy", self._on_window_destroy)

    # -- scheduling -----------------------------------------------------

    def on_scan_complete(self):
        """Arm once the first scan has finished (phase 2, step 1).

        Called from every ``populate_apps``, but only an unarmed
        controller schedules: later scans must not postpone a check that
        is already due.
        """
        if self._source_id is None:
            self.schedule()
        if self._self_source_id is None:
            self.schedule_self()

    def schedule(self):
        """(Re)arm the timer from the current settings."""
        if self._in_flight:
            # The finish handler rearms against the fresh settings.
            return
        self.cancel()
        values = settings.current()
        if not values["auto_check_app_updates"]:
            # Opt-in default (§9.1): off means no timer at all.
            return
        due = max(
            0.0,
            values["last_app_update_check"]
            + values["auto_check_interval_hours"] * 3600
            - time.time(),
        )
        if values["last_app_update_check"] <= 0:
            # Never checked: run soon after the first scan (roadmap 13.8).
            delay = FIRST_CHECK_DELAY_SECONDS + secrets.randbelow(
                FIRST_CHECK_JITTER_SECONDS + 1
            )
        else:
            delay = int(due) + SETTLE_SECONDS + secrets.randbelow(
                JITTER_SECONDS + 1
            )
        self._source_id = GLib.timeout_add_seconds(delay, self._run)

    def cancel(self):
        """Drop the pending timer, if any."""
        source_id, self._source_id = self._source_id, None
        if source_id is not None:
            GLib.source_remove(source_id)

    def schedule_self(self):
        """(Re)arm the self-update timer from the current settings (5.2)."""
        if self._self_in_flight:
            # The finish handler rearms against the fresh settings.
            return
        self.cancel_self()
        values = settings.current()
        if not values["auto_check_self_updates"]:
            # Opt-in default (§9.1): off means no timer at all.
            return
        due = max(
            0.0,
            values["last_self_update_check"]
            + values["auto_check_interval_hours"] * 3600
            - time.time(),
        )
        if values["last_self_update_check"] <= 0:
            delay = FIRST_CHECK_DELAY_SECONDS + secrets.randbelow(
                FIRST_CHECK_JITTER_SECONDS + 1
            )
        else:
            delay = int(due) + SETTLE_SECONDS + secrets.randbelow(
                JITTER_SECONDS + 1
            )
        self._self_source_id = GLib.timeout_add_seconds(delay, self._run_self)

    def cancel_self(self):
        """Drop the pending self-update timer, if any."""
        source_id, self._self_source_id = self._self_source_id, None
        if source_id is not None:
            GLib.source_remove(source_id)

    def _on_window_destroy(self, *_args):
        self.cancel()
        self.cancel_self()

    # -- the check ------------------------------------------------------

    def _run(self):
        """The timer callback: decide whether this moment may run a check."""
        self._source_id = None
        values = settings.current()
        if not values["auto_check_app_updates"]:
            # The toggle went off while the timer waited.
            return GLib.SOURCE_REMOVE
        if self._in_flight:
            # Single in-flight flag (R3 §6.2): never two passes at once.
            return GLib.SOURCE_REMOVE
        if self.window.coordinator.flow is not None:
            # CONCUR-1: a live operation owns the machine. The check is
            # read-only, but it still runs package-manager commands, so it
            # retries instead of competing.
            self._source_id = GLib.timeout_add_seconds(RETRY_SECONDS, self._run)
            return GLib.SOURCE_REMOVE
        if self._metered():
            # No background traffic on a metered link (R2 §4.2 step 2).
            self._source_id = GLib.timeout_add_seconds(RETRY_SECONDS, self._run)
            return GLib.SOURCE_REMOVE
        self._start()
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _metered():
        try:
            monitor = Gio.NetworkMonitor.get_default()
            return bool(monitor is not None and monitor.get_network_metered())
        except Exception:
            # No monitor (or a broken one) must not silence the feature.
            return False

    def _start(self):
        self._in_flight = True
        now = time.time()
        # "checking" is written before the worker starts: a run that dies
        # with the process must leave a truthful status, not a stale
        # "up to date" (the restore pass turns it into "failed").
        settings.update(
            last_app_update_check=now,
            app_update_status="checking",
            app_update_last_checked_at=now,
        )
        deadline = time.monotonic() + BUDGET_SECONDS
        run_async(
            lambda: check_available_updates(
                interactive=False,
                deadline=deadline,
                include_restart_hints=False,
            ),
            on_done=self._finished,
            on_error=self._failed,
            name="auto-update-check",
        )

    def _finished(self, result):
        self._in_flight = False
        if not isinstance(result, tuple) or len(result) != 2:
            self._failed(RuntimeError(f"unexpected report: {result!r}"))
            return
        success, message = result
        self.apply_report(success, message, announce=True)
        self.schedule()

    def _failed(self, error):
        self._in_flight = False
        # An offline run must not nag (R4 §5.1 step 4): no dialog, no
        # toast — only the status changes, and the banner keeps the last
        # good result with its "last checked" timestamp.
        settings.update(
            app_update_status="failed",
            app_update_last_checked_at=time.time(),
        )
        self.schedule()

    # -- the self-update check (roadmap 5.2) -----------------------------

    def _run_self(self):
        """The self-update timer's callback (same guards, local work)."""
        self._self_source_id = None
        values = settings.current()
        if not values["auto_check_self_updates"]:
            # The toggle went off while the timer waited.
            return GLib.SOURCE_REMOVE
        if self._self_in_flight:
            # Single in-flight flag: never two self-checks at once.
            return GLib.SOURCE_REMOVE
        if self.window.coordinator.flow is not None:
            # CONCUR-1: same rule as the app check — a live operation
            # owns the machine, so retry instead of competing.
            self._self_source_id = GLib.timeout_add_seconds(
                RETRY_SECONDS, self._run_self
            )
            return GLib.SOURCE_REMOVE
        # Deliberately no metered guard here: the 5.2 detection reads dpkg
        # status and the cached apt lists — zero network traffic. The
        # GitHub fallback leg (5.3) is the only network this run can
        # generate, so *it* decides (via the flag computed in _start_self)
        # whether the link allows traffic at all.
        self._start_self()
        return GLib.SOURCE_REMOVE

    def _start_self(self):
        self._self_in_flight = True
        # Stamp the attempt before the worker runs: a run that dies with
        # the process must not leave a timer that retries forever.
        settings.update(last_self_update_check=time.time())
        # Read on the main thread (Gio) and handed to the worker: the
        # local APT leg runs either way, only the GitHub leg obeys it.
        allow_network = not self._metered()
        run_async(
            lambda: self._self_check_worker(allow_network=allow_network),
            on_done=self._self_finished,
            on_error=self._self_failed,
            name="auto-self-check",
        )

    @staticmethod
    def _self_check_worker(allow_network=True):
        """The silent self-update check: APT first, GitHub as fallback.

        The signed APT repository is preferred because it is local and
        apt's own GPG verification is the trust anchor; when it has no
        answer (no source configured, not a .deb install) the GitHub
        release check takes the slot — but only on a link that allows
        background traffic, and with the cached ETag so a repeat check
        inside GitHub's unauthenticated rate limit costs a 304 (5.3).
        """
        found = detect_apt_self_update()
        if found is not None:
            return found
        if not allow_network:
            return {"available": False, "skipped": "metered"}
        etag = settings.current()["self_update_etag"] or None
        try:
            result = check_for_update(__version__, etag=etag)
        except (RuntimeError, ValueError, OSError):
            # Quiet by design (R4 §5.1 step 4): no offer is better than a
            # nag, and the cached offer (if any) is left untouched.
            return {"failed": True}
        if result.get("not_modified"):
            return {"not_modified": True, "etag": result.get("etag") or ""}
        result["etag"] = result.get("etag") or ""
        return result

    def _self_finished(self, result):
        self._self_in_flight = False
        if not isinstance(result, dict):
            result = {"available": False}
        if result.get("failed") or result.get("skipped"):
            # A failure or a metered link answers nothing: keep whatever
            # is cached rather than wiping a good offer on a bad day.
            self.schedule_self()
            return
        etag = result.get("etag")
        if isinstance(etag, str) and etag != settings.current()["self_update_etag"]:
            settings.update(self_update_etag=etag)
        if result.get("not_modified"):
            # GitHub confirmed the cached metadata is still current, so
            # the cached offer still is too: leave the banner alone.
            self.schedule_self()
            return
        version = str(result.get("candidate") or result.get("version") or "")
        if result.get("available") and version:
            # Only strings: the settings validator's cache schema. The
            # GitHub route carries its release URL so the banner can tell
            # an "Update through APT" offer from a "Download" one (5.3).
            cache = {"version": version}
            if result.get("url"):
                cache["url"] = str(result["url"])
            settings.update(available_self_update=cache)
            self.window.updates.show_self_update_banner(result)
        else:
            # A fresh "no update" must clear a stale offer (the package
            # may have been upgraded outside Appector since the last
            # check), but only touch the file when something was cached.
            if settings.current()["available_self_update"] is not None:
                settings.update(available_self_update=None)
            self.window.updates.hide_self_update_banner()
        self.schedule_self()

    def _self_failed(self, error):
        self._self_in_flight = False
        # Same quiet rule as the app check: a background failure never
        # opens a dialog; the cached offer (if any) stays on the banner.
        self.schedule_self()

    # -- results --------------------------------------------------------

    def apply_report(self, success, message, *, announce=False):
        """Persist a check's outcome and refresh the banner.

        Shared with the interactive check: whichever path produced the
        report, the count, the status and the banner follow the newest
        data. ``announce`` adds the aggregated toast — background runs
        only, and only when the set of update ids actually changed.
        """
        message = message if isinstance(message, dict) else {}
        updates = message.get("updates") or []
        errors = message.get("errors") or []
        sources = message.get("sources") or []
        ids = sorted(
            {f"{item.get('manager')}:{item.get('id')}" for item in updates}
        )
        previous_ids = settings.current()["app_update_ids"]

        if not success:
            status = "failed"
        elif errors:
            # Some sources answered, some did not: the count is a lower
            # bound and the report must say so (R4 §5.1 step 4).
            status = "partial"
        elif updates:
            status = "updates_available"
        else:
            status = "up_to_date"

        now = time.time()
        persisted = {
            "last_app_update_check": now,
            "pending_app_updates": len(updates),
            "app_update_status": status,
            "app_update_last_checked_at": now,
            "app_update_ids": ids,
            "app_update_sources": sources,
        }
        if success:
            # Only a run that really answered moves the success stamp; a
            # failed run must keep showing when the data was last good.
            persisted["app_update_last_success_at"] = now
        settings.update(**persisted)
        self._publish_update_ids(ids)

        self.window.updates.show_updates_banner(len(updates), sources)

        if announce and updates and ids != previous_ids:
            managers = sorted(
                {str(item.get("manager")) for item in updates if item.get("manager")}
            )
            suffix = f" ({', '.join(managers)})" if managers else ""
            self.window.show_toast(
                f"{len(updates)} update"
                f"{'s' if len(updates) != 1 else ''} available{suffix}"
            )

    def restore(self):
        """Show the banner from the persisted count (survives restarts)."""
        values = settings.current()
        if values["app_update_status"] == "checking":
            # A run that died with its process: nothing is in flight now.
            settings.update(app_update_status="failed")
            values = settings.current()
        values = self._drop_unsupported_persisted_updates(values)
        self._publish_update_ids(values["app_update_ids"])
        if values["pending_app_updates"]:
            self.window.updates.show_updates_banner(
                values["pending_app_updates"], values["app_update_sources"]
            )
        cached = values.get("available_self_update")
        if isinstance(cached, dict) and cached.get("version"):
            # Both offers survive a restart through the one banner (the
            # APT cache carries a version, the GitHub cache adds the
            # release URL that makes it a download offer): announce, don't
            # nag — the banner reappears, no toast.
            self.window.updates.show_self_update_banner(cached)

    def _drop_unsupported_persisted_updates(self, values):
        """Discard pre-fix AppImage entries from a persisted update report.

        Older builds reported AppImage ``.upd_info`` rows as available
        updates even though no updater existed; restoring such a count
        would keep advertising updates that still cannot be installed.
        Drop those ids/sources (and their share of the count) so the next
        check writes a clean report.
        """
        ids = list(values["app_update_ids"])
        sources = list(values["app_update_sources"])

        def supported(identifier):
            return (
                isinstance(identifier, str)
                and identifier.split(":", 1)[0] in SUPPORTED_UPDATE_MANAGERS
            )

        kept_ids = [identifier for identifier in ids if supported(identifier)]
        kept_sources = [
            source
            for source in sources
            if isinstance(source, dict) and source.get("source") != "AppImage"
        ]
        if kept_ids == ids and kept_sources == sources:
            return values

        removed = len(ids) - len(kept_ids)
        count = max(0, int(values["pending_app_updates"]) - removed)
        if not kept_ids and not any(
            source.get("count") for source in kept_sources
        ):
            count = 0
        status = values["app_update_status"]
        if not count and status in {"updates_available", "partial"}:
            status = "not_checked"
        settings.update(
            pending_app_updates=count,
            app_update_ids=kept_ids,
            app_update_sources=kept_sources,
            app_update_status=status,
        )
        return settings.current()

    def _publish_update_ids(self, ids):
        """Push the id set into the rows and the "Has updates" chip.

        Joined on ``(manager, package_id)`` — the same key the report's
        ids are built from — so AppImage, Manual and Leftover rows can
        never match (honesty by construction, R4 §5.1 step 8).
        """
        window = self.window
        window.update_ids = set(ids)

        store = getattr(window, "list_store", None)
        if store is not None:
            for position in range(store.get_n_items()):
                item = store.get_item(position)
                key = f"{item.manager}:{item.package_id}"
                # GObject property: bound badges re-render on notify.
                item.has_update = key in window.update_ids

        chip = getattr(window, "updates_only_toggle", None)
        if chip is not None:
            chip.set_sensitive(bool(window.update_ids))

        # If the set shrank while the chip was on, rows may no longer
        # qualify: re-run the predicate so the list never lies.
        if getattr(window, "updates_only", False):
            window.custom_filter.changed(Gtk.FilterChange.DIFFERENT)
