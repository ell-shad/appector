"""Background update checks for installed apps (roadmap phase 2).

Covers the roadmap's phase-2 test list in one place: the gate-busy skip,
the timer re-arm, the default-on startup check (roadmap 13.8), a settings
change taking effect, the offline state, one-manager failure (partial
results), the never-polkit guarantee, and the banner count from a faked
report — plus the cost controls (global budget, no ``needrestart``) and the
R2 step-5 row badge / "Has updates" chip.

The store and cost-control tests need no display. The controller tests
build a real ``MainWindow``, so they need GTK 4 *and* a display and skip
on headless runs, like the rest of the GUI suite. Every class isolates
``XDG_STATE_HOME`` and resets the settings cache, so no test can touch
the developer's real ``settings.json``.
"""

import json
import os
import tempfile
import time
import typing
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from appector import __version__, actions, settings
from appector.updater import UpdateDownloadError

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Adw, GLib, Gtk

    # auto_updates imports gi at module level: keep it inside the guard
    # so this module still imports on headless runners without python3-gi.
    from appector.app_item import AppItem
    from appector.models import AppEntry
    from appector.ui.controllers.auto_updates import (
        FIRST_CHECK_DELAY_SECONDS,
        FIRST_CHECK_JITTER_SECONDS,
        RETRY_SECONDS,
        AutoUpdateController,
    )
    from appector.window import MainWindow

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


def _fake_report(updates=(), errors=(), sources=(), notes=()):
    return {
        "updates": list(updates),
        # The dialog-facing per-manager counts, derived from the sources.
        "checks": [
            (source["source"], source["count"])
            for source in sources
            if source["status"] == "ok"
        ],
        "errors": list(errors),
        "notes": list(notes),
        "sources": list(sources),
    }


def _sync_run_async(task, on_done=None, on_error=None, name="task",
                    cancellable=None):
    """A run_async stand-in that executes inline (no threads, no idle)."""
    try:
        result = task()
    except Exception as error:
        if on_error is not None:
            on_error(error)
        return
    if on_done is not None:
        on_done(result)


@contextmanager
def _fake_timers():
    """Capture ``timeout_add_seconds`` delays instead of arming real ones."""
    delays = []

    def _add(delay, callback):
        delays.append(delay)
        return 99

    with (
        patch.object(GLib, "timeout_add_seconds", side_effect=_add),
        patch.object(GLib, "source_remove", return_value=True),
    ):
        yield delays


class AutoUpdateStoreTests(unittest.TestCase):
    """The status model's new settings.json keys validate and round-trip."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.path = Path(state_home.name) / "appector" / "settings.json"

        path_patcher = patch(
            "appector.settings.settings_path", return_value=self.path
        )
        path_patcher.start()
        self.addCleanup(path_patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def test_the_status_model_defaults(self):
        loaded = settings.load()
        self.assertEqual(loaded["app_update_status"], "not_checked")
        self.assertEqual(loaded["app_update_ids"], [])
        self.assertEqual(loaded["app_update_sources"], [])
        self.assertEqual(loaded["app_update_last_checked_at"], 0.0)

    def test_an_unknown_status_is_dropped(self):
        self._write({"schema": 1, "app_update_status": "definitely"})

        self.assertEqual(settings.load()["app_update_status"], "not_checked")

    def test_bad_source_results_are_dropped_wholesale(self):
        self._write(
            {
                "schema": 1,
                "app_update_sources": [
                    {"source": "APT", "count": 1, "status": "ok"},
                    # Wrong status: the whole list falls back to default.
                    {"source": "Snap", "count": 2, "status": "meh"},
                ],
            }
        )

        self.assertEqual(settings.load()["app_update_sources"], [])

    def test_good_source_results_round_trip(self):
        wanted = [
            {"source": "APT", "count": 2, "status": "ok"},
            {"source": "Flatpak (user)", "count": 0, "status": "error"},
            {"source": "Snap", "count": 0, "status": "skipped"},
        ]

        settings.update(app_update_sources=wanted)

        self.assertEqual(settings.current()["app_update_sources"], wanted)

    def test_update_ids_must_be_bounded_strings(self):
        self._write({"schema": 1, "app_update_ids": ["APT:ok", 7]})

        self.assertEqual(settings.load()["app_update_ids"], [])

        self._write({"schema": 1, "app_update_ids": ["x" * 600]})

        self.assertEqual(settings.load()["app_update_ids"], [])


# ---------------------------------------------------------------------------
# Controller tests (need a display)
# ---------------------------------------------------------------------------


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class AutoUpdateControllerTests(unittest.TestCase):
    """Scheduling, guards, persistence and presentation of the check."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)
        # Isolate each test: the production default is now on, but these
        # tests opt in explicitly so a single timer is armed at a time.
        settings.update(
            auto_check_app_updates=False,
            auto_check_self_updates=False,
        )

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.auto{uuid.uuid4().hex}"
        )
        # The startup scan never runs under a mocked run_async.
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        # The mocked startup scan never finishes, so it leaves the
        # CONCUR-1 gate held; open it so the busy-guard tests start from
        # a realistic idle gate.
        self._release_dangling_flow()
        self.controller = self.window.auto_updates
        self.addCleanup(self._forget_timer)
        # Toasts are UI noise in tests: capture instead of displaying.
        self.window.show_toast = Mock()

    def _release_dangling_flow(self):
        flow = self.window.coordinator.flow
        if flow is not None:
            self.window._release_flow(flow)

    def _forget_timer(self):
        """Drop the fake timer id without asking GLib to remove it."""
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller._source_id = None
            controller._self_source_id = None

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        if getattr(window, "auto_updates", None) is not None:
            # Tests only ever arm *fake* timer ids: removing them from
            # the real GLib main context would just log a critical.
            window.auto_updates._source_id = None
            window.auto_updates._self_source_id = None
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def _start_patch(self, target, **kwargs):
        """Start a patch and register only *its* stop as a cleanup."""
        patcher = patch(target, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    # -- default-on startup + arming --------------------------------------

    def test_the_default_is_on_but_a_disabled_check_never_arms(self):
        """Roadmap 13.8: default on; an explicit opt-out still wins."""
        self.assertTrue(settings.DEFAULTS["auto_check_app_updates"])

        settings.update(auto_check_app_updates=False)
        self.controller.on_scan_complete()
        self.controller.schedule()

        self.assertIsNone(self.controller._source_id)

    def test_a_first_ever_check_is_armed_shortly_after_the_scan(self):
        settings.update(auto_check_app_updates=True)

        with _fake_timers() as delays:
            self.controller.on_scan_complete()

        self.assertEqual(len(delays), 1)
        # Never checked: a short startup delay, not settle+jitter.
        self.assertGreaterEqual(delays[0], FIRST_CHECK_DELAY_SECONDS)
        self.assertLessEqual(
            delays[0], FIRST_CHECK_DELAY_SECONDS + FIRST_CHECK_JITTER_SECONDS
        )
        self.assertIsNotNone(self.controller._source_id)

    def test_a_second_scan_does_not_postpone_an_armed_check(self):
        settings.update(auto_check_app_updates=True)

        with _fake_timers() as delays:
            self.controller.on_scan_complete()
            self.controller.on_scan_complete()

        self.assertEqual(len(delays), 1)

    # -- guards -----------------------------------------------------------

    def test_a_busy_gate_retries_instead_of_checking(self):
        settings.update(auto_check_app_updates=True)
        check = self._start_patch(
            "appector.ui.controllers.auto_updates.check_available_updates"
        )
        run_async = self._start_patch(
            "appector.ui.controllers.auto_updates.run_async"
        )

        with _fake_timers() as delays:
            flow = self.window.coordinator.begin("test operation")
            self.assertIsNotNone(flow)
            try:
                self.controller._run()
            finally:
                self.window._release_flow(flow)

        run_async.assert_not_called()
        check.assert_not_called()
        # CONCUR-1: retry in ten minutes, not a competing check.
        self.assertEqual(delays, [RETRY_SECONDS])

    def test_a_metered_connection_defers_the_check(self):
        settings.update(auto_check_app_updates=True)
        run_async = self._start_patch(
            "appector.ui.controllers.auto_updates.run_async"
        )

        with _fake_timers() as delays:
            with patch.object(
                AutoUpdateController, "_metered", return_value=True
            ):
                self.controller._run()

        run_async.assert_not_called()
        self.assertEqual(delays, [RETRY_SECONDS])

    def test_only_one_check_can_be_in_flight(self):
        settings.update(auto_check_app_updates=True)
        run_async = self._start_patch(
            "appector.ui.controllers.auto_updates.run_async"
        )

        with _fake_timers() as delays:
            self.controller._in_flight = True
            try:
                self.controller._run()
            finally:
                self.controller._in_flight = False

        run_async.assert_not_called()
        self.assertEqual(delays, [])

    def test_turning_the_toggle_off_while_waiting_cancels_the_run(self):
        with _fake_timers():
            settings.update(auto_check_app_updates=True)
            self.controller.schedule()
            self.assertIsNotNone(self.controller._source_id)

            settings.update(auto_check_app_updates=False)
            self.window._on_settings_changed()

        self.assertIsNone(self.controller._source_id)

    # -- settings changes take effect -------------------------------------

    def test_an_interval_change_re_arms_with_a_new_delay(self):
        settings.update(
            auto_check_app_updates=True,
            auto_check_interval_hours=24,
            last_app_update_check=time.time(),
        )
        with _fake_timers() as delays:
            self.controller.schedule()
            first = delays[-1]

            # The pending24 h wait shrinks to 1 h: the re-armed delay
            # must follow the new setting instead of the old timer.
            settings.update(auto_check_interval_hours=1)
            self.window._on_settings_changed()
            second = delays[-1]

        self.assertLess(second, first)

    # -- the check itself --------------------------------------------------

    def test_the_timer_runs_a_silent_check_and_rearms(self):
        settings.update(auto_check_app_updates=True)
        report = _fake_report(
            updates=[
                {"manager": "APT", "scope": None, "id": "browser",
                 "detail": "1.0 → 2.0"},
                {"manager": "Flatpak", "scope": "user",
                 "id": "org.example.GraphicsEditor", "detail": "2.10 → 2.12"},
            ],
            sources=[
                {"source": "APT", "count": 1, "status": "ok"},
                {"source": "Flatpak (user)", "count": 1, "status": "ok"},
                {"source": "Snap", "count": 0, "status": "ok"},
            ],
        )
        check = self._start_patch(
            "appector.ui.controllers.auto_updates.check_available_updates",
            return_value=(True, report),
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with (
            _fake_timers() as delays,
            patch.object(
                AutoUpdateController, "_metered", return_value=False
            ),
        ):
            self.controller._run()

        # The background contract: silent, unprivileged, budgeted.
        _, kwargs = check.call_args
        self.assertIs(kwargs["interactive"], False)
        self.assertIs(kwargs["include_restart_hints"], False)
        self.assertIn("deadline", kwargs)

        values = settings.current()
        self.assertEqual(values["pending_app_updates"], 2)
        self.assertEqual(values["app_update_status"], "updates_available")
        self.assertGreater(values["last_app_update_check"], 0)
        # Re-armed for the next interval now that the run finished.
        self.assertEqual(len(delays), 1)
        self.assertIsNotNone(self.controller._source_id)
        # A changed id set (first run: empty) announces exactly once.
        self.window.show_toast.assert_called_once()

    def test_an_offline_failure_is_persisted_and_never_nags(self):
        settings.update(auto_check_app_updates=True)

        def _offline(task, on_done=None, on_error=None, name="task",
                     cancellable=None):
            on_error(OSError("network is unreachable"))

        with (
            _fake_timers(),
            patch(
                "appector.ui.controllers.auto_updates.run_async",
                side_effect=_offline,
            ),
            patch.object(
                AutoUpdateController, "_metered", return_value=False
            ),
        ):
            self.controller._run()

        values = settings.current()
        self.assertEqual(values["app_update_status"], "failed")
        self.assertGreater(values["app_update_last_checked_at"], 0)
        # No toast, no dialog: the banner (if any) keeps the last good
        # result with its "last checked" timestamp.
        self.window.show_toast.assert_not_called()
        self.assertFalse(self.window.updates_banner.get_revealed())

    def test_one_manager_failing_yields_a_partial_result(self):
        report = _fake_report(
            updates=[
                {"manager": "APT", "scope": None, "id": "curl",
                 "detail": "8.0 → 9.0"},
            ],
            errors=["Snap update check failed: lock held by apt"],
            sources=[
                {"source": "APT", "count": 1, "status": "ok"},
                {"source": "Snap", "count": 0, "status": "error"},
            ],
        )

        self.controller.apply_report(True, report)

        values = settings.current()
        self.assertEqual(values["app_update_status"], "partial")
        self.assertEqual(values["pending_app_updates"], 1)
        self.assertEqual(len(values["app_update_sources"]), 2)
        self.assertTrue(self.window.updates_banner.get_revealed())

    def test_a_successful_check_with_no_updates_clears_the_banner(self):
        # First: a run that found something, so the banner is up.
        self.controller.apply_report(
            True,
            _fake_report(
                updates=[{"manager": "APT", "scope": None, "id": "curl",
                          "detail": "8.0 → 9.0"}],
                sources=[{"source": "APT", "count": 1, "status": "ok"}],
            ),
        )
        self.assertTrue(self.window.updates_banner.get_revealed())

        # Then: a clean run must clear count, status and banner.
        self.controller.apply_report(True, _fake_report())

        values = settings.current()
        self.assertEqual(values["app_update_status"], "up_to_date")
        self.assertEqual(values["pending_app_updates"], 0)
        self.assertFalse(self.window.updates_banner.get_revealed())

    # -- presentation -------------------------------------------------------

    def test_the_banner_count_comes_from_the_faked_report(self):
        report = _fake_report(
            updates=[
                {"manager": "APT", "scope": None, "id": "curl",
                 "detail": "8.0 → 9.0"},
                {"manager": "Snap", "scope": None, "id": "htop",
                 "detail": "3.0 → 3.2"},
            ],
            sources=[
                {"source": "APT", "count": 1, "status": "ok"},
                {"source": "Snap", "count": 1, "status": "ok"},
            ],
        )

        self.controller.apply_report(True, report)

        banner = self.window.updates_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("2 updates", banner.get_title())
        self.assertIn("APT", banner.get_title())
        self.assertIn("Snap", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Review")

    def test_the_banner_never_announces_a_zero(self):
        self.controller.apply_report(True, _fake_report())

        self.assertFalse(self.window.updates_banner.get_revealed())

    def test_the_toast_only_fires_when_the_id_set_changes(self):
        one = _fake_report(
            updates=[
                {"manager": "APT", "scope": None, "id": "curl",
                 "detail": "8.0 → 9.0"},
            ],
            sources=[{"source": "APT", "count": 1, "status": "ok"}],
        )
        two = _fake_report(
            updates=[
                {"manager": "APT", "scope": None, "id": "curl",
                 "detail": "8.0 → 9.0"},
                {"manager": "APT", "scope": None, "id": "vim",
                 "detail": "9.0 → 9.1"},
            ],
            sources=[{"source": "APT", "count": 2, "status": "ok"}],
        )

        # ``announce`` is the background run's flag; the interactive
        # dialog is its own announcement and never toasts.
        self.controller.apply_report(True, one, announce=True)
        self.controller.apply_report(True, one, announce=True)  # same ids
        self.controller.apply_report(True, two, announce=True)  # new id
        self.controller.apply_report(True, two)  # interactive: silent

        self.assertEqual(self.window.show_toast.call_count, 2)

    def test_review_reruns_the_interactive_check(self):
        # Freshness + consent (R1 §7.3 step 3): the banner never shows a
        # cached report as if it were the dialog's.
        with patch.object(
            self.window.updates, "on_check_updates_clicked"
        ) as clicked:
            self.window.updates.on_updates_banner_clicked()

        clicked.assert_called_once()

    def test_restore_rebuilds_the_banner_from_the_persisted_count(self):
        settings.update(
            pending_app_updates=3,
            app_update_status="updates_available",
            app_update_ids=["APT:browser"],
            app_update_sources=[
                {"source": "APT", "count": 3, "status": "ok"}
            ],
        )

        self.controller.restore()

        self.assertTrue(self.window.updates_banner.get_revealed())
        self.assertIn("3 updates", self.window.updates_banner.get_title())
        self.assertEqual(self.window.update_ids, {"APT:browser"})

    def test_restore_turns_a_dead_check_into_failed(self):
        settings.update(app_update_status="checking")

        self.controller.restore()

        self.assertEqual(
            settings.current()["app_update_status"], "failed"
        )

    def test_restore_drops_stale_appimage_updates_from_old_reports(self):
        # Pre-fix reports could leave an AppImage "update" in settings;
        # it must not reappear as a banner that still cannot be updated.
        settings.update(
            pending_app_updates=1,
            app_update_status="partial",
            app_update_ids=[
                "AppImage:/home/user/Downloads/ElixirOffice-x86_64.AppImage"
            ],
            app_update_sources=[
                {"source": "AppImage", "count": 1, "status": "ok"},
                {"source": "APT", "count": 0, "status": "ok"},
            ],
        )

        self.controller.restore()

        self.assertFalse(self.window.updates_banner.get_revealed())
        self.assertEqual(self.window.update_ids, set())
        values = settings.current()
        self.assertEqual(values["pending_app_updates"], 0)
        self.assertEqual(values["app_update_ids"], [])
        self.assertEqual(
            values["app_update_sources"],
            [{"source": "APT", "count": 0, "status": "ok"}],
        )
        self.assertEqual(values["app_update_status"], "not_checked")

    def test_restore_keeps_supported_updates_alongside_stale_appimage_ones(self):
        settings.update(
            pending_app_updates=2,
            app_update_status="updates_available",
            app_update_ids=[
                "APT:browser",
                "AppImage:/home/user/Downloads/Tool.AppImage",
            ],
            app_update_sources=[
                {"source": "APT", "count": 1, "status": "ok"},
                {"source": "AppImage", "count": 1, "status": "ok"},
            ],
        )

        self.controller.restore()

        values = settings.current()
        self.assertEqual(values["pending_app_updates"], 1)
        self.assertEqual(values["app_update_ids"], ["APT:browser"])
        self.assertEqual(
            values["app_update_sources"],
            [{"source": "APT", "count": 1, "status": "ok"}],
        )
        self.assertTrue(self.window.updates_banner.get_revealed())
        self.assertIn("1 update", self.window.updates_banner.get_title())
        self.assertEqual(self.window.update_ids, {"APT:browser"})

    # -- never prompts polkit ----------------------------------------------

    def test_the_background_check_never_asks_polkit_for_root(self):
        """Reuse the tests/test_regressions.py:1116 harness, end to end."""
        settings.update(auto_check_app_updates=True)

        # Hermetic home: scanners and the background check must not see
        # the developer's own files while this test asserts exact state.
        empty_home = Path(self.state_home) / "home"

        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: (
                    "/usr/bin/apt" if name == "apt" else None
                ),
            ),
            patch(
                "appector.actions._run_command_raw", return_value=(0, "")
            ),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch.object(Path, "home", return_value=empty_home),
            patch("appector.helper_client.apt_update") as refresh,
            patch(
                "appector.ui.controllers.auto_updates.run_async",
                side_effect=_sync_run_async,
            ),
            patch.object(
                AutoUpdateController, "_metered", return_value=False
            ),
            _fake_timers(),
        ):
            self.controller.schedule()
            self.controller._run()

        # interactive=False → no list refresh, hence no polkit prompt.
        refresh.assert_not_called()
        self.assertEqual(
            settings.current()["app_update_status"], "up_to_date"
        )


# ---------------------------------------------------------------------------
# Self-update scheduling (roadmap 5.2)
# ---------------------------------------------------------------------------


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SelfUpdateSchedulerTests(unittest.TestCase):
    """The 5.2 timer: local-only, default-on, and quiet on failure."""

    FOUND: typing.ClassVar = {
        "available": True, "installed": "0.4.2", "candidate": "0.5.0",
    }
    NONE_FOUND: typing.ClassVar = {
        "available": False, "installed": "0.5.0", "candidate": "0.5.0",
    }

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)
        # Isolate the self timer: production defaults are on, but these
        # tests arm one check at a time.
        settings.update(
            auto_check_app_updates=False,
            auto_check_self_updates=False,
        )

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.self{uuid.uuid4().hex}"
        )
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        dangling = self.window.coordinator.flow
        if dangling is not None:
            self.window._release_flow(dangling)
        self.controller = self.window.auto_updates
        self.window.show_toast = Mock()

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        if getattr(window, "auto_updates", None) is not None:
            window.auto_updates._source_id = None
            window.auto_updates._self_source_id = None
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def _start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    # -- arming -----------------------------------------------------------

    def test_the_self_check_never_arms_while_the_toggle_is_off(self):
        settings.update(auto_check_self_updates=False)

        self.controller.schedule_self()

        self.assertIsNone(self.controller._self_source_id)

    def test_a_first_scan_arms_both_checks(self):
        settings.update(
            auto_check_app_updates=True, auto_check_self_updates=True
        )

        with _fake_timers() as delays:
            self.controller.on_scan_complete()

        self.assertEqual(len(delays), 2)
        self.assertIsNotNone(self.controller._source_id)
        self.assertIsNotNone(self.controller._self_source_id)

    def test_a_busy_gate_retries_the_self_check_instead_of_competing(self):
        settings.update(auto_check_self_updates=True)
        run_async = self._start_patch(
            "appector.ui.controllers.auto_updates.run_async"
        )

        with _fake_timers() as delays:
            flow = self.window.coordinator.begin("test operation")
            self.assertIsNotNone(flow)
            try:
                self.controller._run_self()
            finally:
                self.window._release_flow(flow)

        run_async.assert_not_called()
        self.assertEqual(delays, [RETRY_SECONDS])

    def test_only_one_self_check_can_be_in_flight(self):
        settings.update(auto_check_self_updates=True)
        run_async = self._start_patch(
            "appector.ui.controllers.auto_updates.run_async"
        )

        with _fake_timers() as delays:
            self.controller._self_in_flight = True
            try:
                self.controller._run_self()
            finally:
                self.controller._self_in_flight = False

        run_async.assert_not_called()
        self.assertEqual(delays, [])

    def test_turning_the_self_toggle_off_cancels_the_timer(self):
        with _fake_timers():
            settings.update(auto_check_self_updates=True)
            self.controller.schedule_self()
            self.assertIsNotNone(self.controller._self_source_id)

            settings.update(auto_check_self_updates=False)
            self.window._on_settings_changed()

        self.assertIsNone(self.controller._self_source_id)

    def test_a_metered_connection_does_not_defer_the_self_check(self):
        # Deliberate: detection is local-only (dpkg + cached lists), so
        # no traffic leaves the host on a metered link.
        settings.update(auto_check_self_updates=True)
        detect = self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with (
            _fake_timers(),
            patch.object(
                AutoUpdateController, "_metered", return_value=True
            ),
        ):
            self.controller._run_self()

        detect.assert_called_once()

    # -- the check itself --------------------------------------------------

    def test_a_found_update_caches_the_version_and_shows_the_banner(self):
        settings.update(auto_check_self_updates=True)
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        values = settings.current()
        self.assertEqual(values["available_self_update"], {"version": "0.5.0"})
        self.assertGreater(values["last_self_update_check"], 0)
        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Update")
        # Announce, don't nag: the banner alone is the announcement.
        self.window.show_toast.assert_not_called()

    def test_an_up_to_date_result_clears_a_stale_offer(self):
        settings.update(
            auto_check_self_updates=True,
            available_self_update={"version": "0.5.0"},
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=self.NONE_FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        self.assertIsNone(settings.current()["available_self_update"])
        self.assertFalse(self.window.self_update_banner.get_revealed())

    def test_the_github_fallback_answers_when_apt_has_none(self):
        # No APT source configured: the 5.3 fallback reads the release
        # metadata and offers the download instead (local answer first,
        # network only when there is nothing local to say).
        settings.update(auto_check_self_updates=True)
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=None,
        )
        github = self._start_patch(
            "appector.ui.controllers.auto_updates.check_for_update",
            return_value={
                "available": True,
                "version": "0.5.0",
                "tag": "v0.5.0",
                "url": "https://github.com/ell-shad/appector/releases/tag/v0.5.0",
                "etag": '"abc123"',
            },
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        github.assert_called_once_with(__version__, etag=None)
        values = settings.current()
        self.assertEqual(
            values["available_self_update"],
            {
                "version": "0.5.0",
                "url": "https://github.com/ell-shad/appector/releases/tag/v0.5.0",
            },
        )
        self.assertEqual(values["self_update_etag"], '"abc123"')
        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Download")
        # Announce, don't nag: the banner alone is the announcement.
        self.window.show_toast.assert_not_called()

    def test_the_github_fallback_offers_nothing_when_nothing_is_newer(self):
        settings.update(auto_check_self_updates=True)
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=None,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.check_for_update",
            return_value={
                "available": False,
                "version": "0.4.2",
                "url": "https://example.invalid",
                "etag": None,
            },
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        self.assertIsNone(settings.current()["available_self_update"])
        self.assertFalse(self.window.self_update_banner.get_revealed())

    def test_the_github_leg_is_skipped_on_a_metered_link(self):
        # The APT leg is local and still runs; only the network leg
        # obeys the metered guard (roadmap 5.3 step 1).
        settings.update(auto_check_self_updates=True)
        detect = self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=None,
        )
        github = self._start_patch(
            "appector.ui.controllers.auto_updates.check_for_update"
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with (
            _fake_timers(),
            patch.object(AutoUpdateController, "_metered", return_value=True),
        ):
            self.controller._run_self()

        detect.assert_called_once()
        github.assert_not_called()
        self.assertIsNone(settings.current()["available_self_update"])

    def test_the_github_leg_reuses_the_cached_etag(self):
        settings.update(
            auto_check_self_updates=True, self_update_etag='"cached"'
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=None,
        )
        github = self._start_patch(
            "appector.ui.controllers.auto_updates.check_for_update",
            return_value={
                "not_modified": True,
                "etag": '"cached"',
            },
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        github.assert_called_once_with(__version__, etag='"cached"')

    def test_a_failed_github_check_keeps_the_cached_offer(self):
        # Offline: the network leg answers nothing, so a good offer must
        # not be wiped by a bad connection (R4 §5.1 step 4).
        cached = {
            "version": "0.5.0",
            "url": "https://github.com/ell-shad/appector/releases/tag/v0.5.0",
        }
        settings.update(
            auto_check_self_updates=True, available_self_update=dict(cached)
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=None,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.check_for_update",
            side_effect=RuntimeError("offline"),
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )

        with _fake_timers():
            self.controller._run_self()

        self.assertEqual(
            settings.current()["available_self_update"], cached
        )
        self.assertEqual(settings.current()["self_update_etag"], "")

    def test_a_failing_self_check_never_nags(self):
        settings.update(auto_check_self_updates=True)

        def _broken(task, on_done=None, on_error=None, name="task",
                    cancellable=None):
            on_error(OSError("boom"))

        with (
            _fake_timers(),
            patch(
                "appector.ui.controllers.auto_updates.run_async",
                side_effect=_broken,
            ),
        ):
            self.controller._run_self()

        self.window.show_toast.assert_not_called()
        self.assertFalse(self.window.self_update_banner.get_revealed())
        self.controller._self_source_id = None  # rearmed against fake ids

    def test_restore_rebuilds_the_self_banner_from_the_cache(self):
        settings.update(available_self_update={"version": "0.5.0"})

        self.controller.restore()

        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())

    def test_restore_rebuilds_the_github_banner_from_the_cache(self):
        # The 5.3 download offer survives a restart too: same banner,
        # but the route and the button follow the cached URL.
        settings.update(
            available_self_update={
                "version": "0.5.0",
                "url": "https://example.invalid/release",
            }
        )

        self.controller.restore()

        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Download")

    def test_the_self_check_never_prompts_polkit(self):
        """R4 §5.2: the background self path has no privileged surface."""
        settings.update(auto_check_self_updates=True)
        detect = self._start_patch(
            "appector.ui.controllers.auto_updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.auto_updates.run_async",
            side_effect=_sync_run_async,
        )
        run_helper = self._start_patch("appector.helper_client.run_helper")
        apt_update = self._start_patch("appector.helper_client.apt_update")

        with _fake_timers():
            self.controller._run_self()

        detect.assert_called_once()
        run_helper.assert_not_called()
        apt_update.assert_not_called()


# ---------------------------------------------------------------------------
# Self-update presentation + install route (roadmap 5.2)
# ---------------------------------------------------------------------------


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class SelfUpdateInstallRouteTests(unittest.TestCase):
    """Banner → consent → the *existing* apt-upgrade helper path."""

    FOUND: typing.ClassVar = {
        "available": True, "installed": "0.4.2", "candidate": "0.5.0",
    }
    NONE_FOUND: typing.ClassVar = {
        "available": False, "installed": "0.5.0", "candidate": "0.5.0",
    }

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": state_home.name})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.route{uuid.uuid4().hex}"
        )
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        dangling = self.window.coordinator.flow
        if dangling is not None:
            self.window._release_flow(dangling)
        self.window.show_toast = Mock()
        self.controller = self.window.updates

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def _start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    # -- banner -----------------------------------------------------------

    def test_the_banner_shows_the_found_version_with_an_update_button(self):
        self.controller.show_self_update_banner(self.FOUND)

        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Update")

    def test_the_restored_cache_uses_the_version_field(self):
        self.controller.show_self_update_banner({"version": "0.5.0"})

        self.assertIn("0.5.0", self.window.self_update_banner.get_title())

    # -- the click re-detects before anything is offered ------------------

    def test_a_stale_banner_is_dismissed_when_nothing_is_newer(self):
        # The package was upgraded outside Appector since the check.
        self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=self.NONE_FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.updates.run_async",
            side_effect=_sync_run_async,
        )
        started = self._start_patch(
            "appector.ui.controllers.updates.UpdatesController."
            "start_available_updates"
        )

        self.controller.show_self_update_banner(self.FOUND)
        self.assertTrue(self.window.self_update_banner.get_revealed())
        self.controller.on_self_update_banner_clicked()

        self.assertFalse(self.window.self_update_banner.get_revealed())
        started.assert_not_called()

    def test_the_click_falls_back_to_the_github_path_when_apt_says_no(self):
        # detect() returns None when the APT source is not configured:
        # the menu's GitHub route stays reachable through the fallback.
        detect = self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=None,
        )
        self._start_patch(
            "appector.ui.controllers.updates.run_async",
            side_effect=_sync_run_async,
        )

        self.controller.on_self_update_banner_clicked()

        detect.assert_called_once()

    def test_a_confirmed_update_routes_through_the_existing_apt_upgrade(self):
        """R4 §5.2: zero new privileged surface — reuse start_available_updates."""
        detect = self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.updates.run_async",
            side_effect=_sync_run_async,
        )
        started = self._start_patch(
            "appector.ui.controllers.updates.UpdatesController."
            "start_available_updates"
        )

        self.controller.show_self_update_banner(self.FOUND)
        self.controller.on_self_update_banner_clicked()
        # The consent dialog is up: answer its Update response.
        dialog = self._latest_dialog()
        dialog.emit("response", "update")

        detect.assert_called()
        started.assert_called_once()
        updates = started.call_args.args[0]
        self.assertEqual(
            updates,
            [{"manager": "APT", "scope": None, "id": "appector",
              "detail": "0.4.2 → 0.5.0"}],
        )
        self.assertTrue(self.controller._self_update_install)

    def test_cancelling_the_consent_dialog_installs_nothing(self):
        self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        self._start_patch(
            "appector.ui.controllers.updates.run_async",
            side_effect=_sync_run_async,
        )
        started = self._start_patch(
            "appector.ui.controllers.updates.UpdatesController."
            "start_available_updates"
        )

        self.controller.on_self_update_banner_clicked()
        dialog = self._latest_dialog()
        dialog.emit("response", "cancel")

        started.assert_not_called()
        self.assertFalse(self.controller._self_update_install)

    # -- the release download (roadmap 5.3) ------------------------------

    RELEASE: typing.ClassVar = {
        "available": True,
        "version": "0.5.0",
        "tag": "v0.5.0",
        "url": "https://github.com/ell-shad/appector/releases/tag/v0.5.0",
        "notes": "Fixes the things.",
        "etag": '"abc123"',
        "assets": [],
    }
    DOWNLOAD: typing.ClassVar = {
        "deb": "/home/user/.cache/appector/updates/appector_0.5.0_all.deb",
        "manifest": "/home/user/.cache/appector/updates/SHA256SUMS",
        "signature": None,
        "size": 468384,
        "assets": {},
    }
    VERIFIED: typing.ClassVar = {
        "sha256": "ab" * 32,
        "version": "0.5.0",
        "size": 468384,
        "signature": "unavailable",
        "notes": ["checksums verified"],
    }

    def _patch_download(self, *, release=None, download=None, error=None):
        """Stand in for the whole check → download → verify worker."""
        self._start_patch(
            "appector.ui.controllers.updates.check_for_update",
            return_value=dict(release if release is not None else self.RELEASE),
        )
        self._start_patch(
            "appector.ui.controllers.updates.download_release_update",
            side_effect=error,
            return_value=None if error is not None else dict(self.DOWNLOAD),
        )
        self._start_patch(
            "appector.ui.controllers.updates.verify_release_update",
            return_value=dict(self.VERIFIED),
        )
        self._start_patch(
            "appector.ui.controllers.updates.run_async",
            side_effect=_sync_run_async,
        )

    def _start_review(self):
        return self._start_patch(
            "appector.ui.controllers.install_files."
            "InstallFilesController.start_deb_install_review",
            return_value=Mock(),
        )

    def test_the_github_offer_announces_a_download(self):
        self.controller.show_self_update_banner(
            {"version": "0.5.0", "url": self.RELEASE["url"]}
        )

        banner = self.window.self_update_banner
        self.assertTrue(banner.get_revealed())
        self.assertIn("0.5.0", banner.get_title())
        self.assertIn("Download", banner.get_title())
        self.assertEqual(banner.get_button_label(), "Download")

    def test_the_github_banner_click_starts_the_download(self):
        started = self._start_patch(
            "appector.ui.controllers.updates."
            "UpdatesController.start_self_update_download"
        )

        self.controller.show_self_update_banner(
            {"version": "0.5.0", "url": self.RELEASE["url"]}
        )
        self.controller.on_self_update_banner_clicked()

        started.assert_called_once()

    def test_a_downloaded_update_is_verified_then_offered(self):
        self._patch_download()
        review = self._start_review()

        self.controller.start_self_update_download()

        # The consent dialog carries the facts roadmap step 4 requires.
        dialog = self._latest_dialog()
        body = dialog.get_body()
        self.assertIn("0.5.0", body)
        self.assertIn("ab" * 32, body)  # the digest
        self.assertIn(self.RELEASE["url"], body)  # the install source
        self.assertIn(self.RELEASE["notes"], body)  # the release notes

        dialog.emit("response", "install")

        review.assert_called_once()
        self.assertEqual(
            review.call_args.args[0],
            ["/home/user/.cache/appector/updates/appector_0.5.0_all.deb"],
        )
        self.assertTrue(self.controller._self_update_install)
        self.assertEqual(self.controller._self_update_version, "0.5.0")

    def test_a_download_cannot_start_while_the_gate_is_held(self):
        # Another operation owns the gate: no download, no dialog, and
        # above all no state that could later report an install.
        self._patch_download()
        review = self._start_review()
        flow = self.window.coordinator.begin("test operation")

        try:
            self.controller.start_self_update_download()
        finally:
            self.window._release_flow(flow)

        review.assert_not_called()
        self.assertFalse(self.controller._self_update_install)

    def test_declining_the_download_consent_installs_nothing(self):
        self._patch_download()
        review = self._start_review()

        self.controller.start_self_update_download()
        self._latest_dialog().emit("response", "cancel")

        review.assert_not_called()
        self.assertFalse(self.controller._self_update_install)

    def test_a_failed_download_reports_and_installs_nothing(self):
        self._patch_download(error=UpdateDownloadError("network is down"))
        review = self._start_review()
        self.window.show_message = Mock()

        self.controller.start_self_update_download()

        self.window.show_message.assert_called_once()
        self.assertIn(
            "network is down", self.window.show_message.call_args.args[1]
        )
        review.assert_not_called()
        self.assertFalse(self.controller._self_update_install)

    def test_a_menu_check_can_start_the_download(self):
        self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=None,
        )
        self._start_patch(
            "appector.ui.controllers.updates.check_for_update",
            return_value=dict(self.RELEASE),
        )
        started = self._start_patch(
            "appector.ui.controllers.updates."
            "UpdatesController.start_self_update_download"
        )
        flow = self.window.begin_flow("appector update check")
        self.assertIsNotNone(flow)
        try:
            self.controller._check_appector_updates_worker(flow)
            self._pump_main_context()
        finally:
            self.window._release_flow(flow)

        # The offer is cached and announced before it is acted on.
        self.assertEqual(
            settings.current()["available_self_update"],
            {"version": "0.5.0", "url": self.RELEASE["url"]},
        )
        dialog = self._latest_dialog()
        dialog.emit("response", "download")
        started.assert_called_once()

    # -- the menu path prefers the signed repo ----------------------------

    def test_the_menu_check_prefers_the_signed_repository(self):
        detect = self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        github = self._start_patch(
            "appector.ui.controllers.updates.check_for_update"
        )
        flow = self.window.begin_flow("appector update check")
        self.assertIsNotNone(flow)
        try:
            self.controller._check_appector_updates_worker(flow)
            # The result lands on the main loop via idle_add.
            self._pump_main_context()
        finally:
            self.window._release_flow(flow)

        detect.assert_called_once()
        github.assert_not_called()

    def test_the_menu_check_falls_back_to_github_without_an_apt_source(self):
        self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=None,
        )
        github = self._start_patch(
            "appector.ui.controllers.updates.check_for_update",
            return_value={"version": "0.5.0", "available": True,
                          "url": "https://example.invalid"},
        )
        flow = self.window.begin_flow("appector update check")
        self.assertIsNotNone(flow)
        try:
            self.controller._check_appector_updates_worker(flow)
            self._pump_main_context()
        finally:
            self.window._release_flow(flow)

        github.assert_called_once()

    def test_a_menu_check_caches_and_offers_the_apt_upgrade(self):
        self._start_patch(
            "appector.ui.controllers.updates.detect_apt_self_update",
            return_value=self.FOUND,
        )
        started = self._start_patch(
            "appector.ui.controllers.updates.UpdatesController."
            "start_available_updates"
        )
        flow = self.window.begin_flow("appector update check")
        self.assertIsNotNone(flow)
        try:
            self.controller._check_appector_updates_worker(flow)
            self._pump_main_context()
        finally:
            self.window._release_flow(flow)

        self.assertEqual(
            settings.current()["available_self_update"],
            {"version": "0.5.0"},
        )
        dialog = self._latest_dialog()
        dialog.emit("response", "update")
        started.assert_called_once()
        self.assertEqual(started.call_args.args[0][0]["id"], "appector")

    # -- post-install ------------------------------------------------------

    def test_a_successful_install_clears_the_offer_and_says_how_to_restart(self):
        self.controller._self_update_install = True
        self.controller._self_update_version = "0.5.0"
        settings.update(available_self_update={"version": "0.5.0"})

        self.controller.on_available_updates_finished(
            Mock(), Mock(), True, {}
        )

        self.assertIsNone(settings.current()["available_self_update"])
        self.assertFalse(self.window.self_update_banner.get_revealed())
        self.window.show_toast.assert_called_once()
        self.assertIn(
            "0.5.0", self.window.show_toast.call_args.args[0]
        )

    def _pump_main_context(self):
        """Drain the main loop so ``idle_add`` result callbacks ran."""
        context = GLib.MainContext.default()
        for _ in range(20):
            if not context.pending():
                return
            context.iteration(False)

    def _latest_dialog(self):
        """The Adw.AlertDialog the controller just presented, if any."""
        # The consent dialog is a widget of the window, not a toplevel,
        # so walk each toplevel's children for it.
        self._pump_main_context()
        for window in Gtk.Window.list_toplevels():
            dialog = self._find_alert(window)
            if dialog is not None:
                return dialog
        self.fail("no consent dialog was presented")

    def _find_alert(self, widget):
        if isinstance(widget, Adw.AlertDialog):
            return widget
        child = widget.get_first_child()
        while child is not None:
            found = self._find_alert(child)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None


# ---------------------------------------------------------------------------
# Row badge + "Has updates" chip (R2 step 5)
# ---------------------------------------------------------------------------


@unittest.skipUnless(GTK_AVAILABLE, "GTK 4 + a display are not available")
class UpdateBadgeTests(unittest.TestCase):
    """Rows and the filter chip follow the last check's id set."""

    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": state_home.name})
        patcher.start()
        self.addCleanup(patcher.stop)

        settings.reset()
        self.addCleanup(settings.reset)

        self.app = Adw.Application(
            application_id=f"com.appector.appector.test.badge{uuid.uuid4().hex}"
        )
        scan_patcher = patch(
            "appector.ui.controllers.scanning.run_async", Mock()
        )
        scan_patcher.start()
        self.addCleanup(scan_patcher.stop)

        self.window = MainWindow(self.app)
        self.addCleanup(self._destroy_window)
        # The mocked startup scan never finishes: open the gate it held.
        dangling = self.window.coordinator.flow
        if dangling is not None:
            self.window._release_flow(dangling)

        self.browser = AppItem(
            AppEntry(name="Browser", manager="APT", source="stable",
                     package_id="browser")
        )
        self.appimage = AppItem(
            AppEntry(name="Tool", manager="AppImage", source="manual",
                     package_id="tool.AppImage")
        )
        self.window.list_store.append(self.browser)
        self.window.list_store.append(self.appimage)

    def _destroy_window(self):
        window = getattr(self, "window", None)
        if window is None:
            return
        pending = getattr(window, "_search_debounce_id", None)
        if pending is not None:
            GLib.source_remove(pending)
            window._search_debounce_id = None
        self.window = None
        try:
            window.destroy()
        except Exception:
            pass

    def _apply(self, ids):
        updates = [
            {"manager": manager, "scope": None, "id": package_id,
             "detail": "1.0 → 2.0"}
            for manager, package_id in (
                tuple(identifier.split(":", 1)) for identifier in ids
            )
        ]
        self.window.auto_updates.apply_report(
            True,
            _fake_report(
                updates=updates,
                sources=[{
                    "source": "APT",
                    "count": len(updates),
                    "status": "ok",
                }],
            ),
        )

    def test_the_chip_starts_insensitive(self):
        self.assertFalse(self.window.updates_only_toggle.get_sensitive())

    def test_a_report_flags_only_the_matching_rows(self):
        self._apply(["APT:browser"])

        self.assertTrue(self.browser.has_update)
        # Honesty by construction: AppImage/manual never join the id set.
        self.assertFalse(self.appimage.has_update)
        self.assertTrue(self.window.updates_only_toggle.get_sensitive())
        self.assertEqual(self.window.update_ids, {"APT:browser"})

    def test_a_new_report_unflags_rows_the_update_went_away_for(self):
        self._apply(["APT:browser"])
        self.assertTrue(self.browser.has_update)

        self._apply([])

        self.assertFalse(self.browser.has_update)

    def test_the_has_updates_chip_filters_the_list(self):
        self._apply(["APT:browser"])
        toggle = self.window.updates_only_toggle
        toggle.set_active(True)

        self.assertTrue(self.window.updates_only)
        self.assertTrue(self.window.filtering.filter_func(self.browser))
        self.assertFalse(self.window.filtering.filter_func(self.appimage))

        toggle.set_active(False)

        self.assertTrue(self.window.filtering.filter_func(self.appimage))

    def test_the_updates_column_exists_after_version(self):
        titles = [column.get_title() for column
                  in self.window.column_view.get_columns()]
        self.assertIn("Updates", titles)
        self.assertLess(
            titles.index("Updates"), titles.index("Installed"),
            "Updates sits between Version and Installed",
        )

    @staticmethod
    def _bind_updates_cell(window, item):
        """Bind one Updates cell; return (columns, factory, row, widgets).

        The cell has three states in one slot — clickable flag, plain
        flag, dash — in that order.
        """
        class _Row:
            def __init__(self):
                self.child = None
                self.item = None

            def set_child(self, child):
                self.child = child

            def get_child(self):
                return self.child

            def set_item(self, item):
                self.item = item

            def get_item(self):
                return self.item

        column = window.column_widgets["updates"]
        factory = column.get_factory()
        row = _Row()
        columns = window.columns
        columns.on_setup_updates_cell(factory, row)
        row.set_item(item)
        columns.on_bind_updates_cell(factory, row)

        widgets = []
        child = row.get_child().get_first_child()
        while child is not None:
            widgets.append(child)
            child = child.get_next_sibling()
        return columns, factory, row, widgets

    def test_the_updates_cell_follows_the_flag_live(self):
        columns, factory, row, widgets = self._bind_updates_cell(
            self.window, self.browser
        )
        button, flag, dash = widgets

        # No update: the dash, exactly as the cell always read.
        self.assertTrue(dash.get_visible())
        self.assertFalse(button.get_visible())
        self.assertFalse(flag.get_visible())

        self._apply(["APT:browser"])
        # APT has a changelog, so the flag itself becomes the button
        # that opens the pane (N-12).
        self.assertTrue(button.get_visible())
        self.assertFalse(dash.get_visible())
        self.assertFalse(flag.get_visible())

        self._apply([])
        self.assertTrue(dash.get_visible())
        self.assertFalse(button.get_visible())

        columns.on_unbind_updates_cell(factory, row)

    def test_clicking_the_flag_opens_the_changelog_pane(self):
        columns, factory, row, widgets = self._bind_updates_cell(
            self.window, self.browser
        )
        button = widgets[0]
        self._apply(["APT:browser"])

        with patch(
            "appector.ui.controllers.columns.show_changelog"
        ) as show:
            button.emit("clicked")

        # The pane gets the flag's own routing data: manager, id, and
        # the Flatpak scope/origin fields (empty for APT).
        show.assert_called_once_with(button, "APT", "browser", "", "stable")

        columns.on_unbind_updates_cell(factory, row)

    def test_an_update_without_a_changelog_keeps_the_plain_flag(self):
        # Snap updates exist but snapd publishes no changelog: the
        # flag stays a label — a door to nothing would only disappoint.
        snap = AppItem(
            AppEntry(
                name="SnapApp", manager="Snap", source="stable",
                package_id="snapapp",
            )
        )
        columns, factory, row, widgets = self._bind_updates_cell(
            self.window, snap
        )
        button, flag, dash = widgets

        snap.has_update = True

        self.assertTrue(flag.get_visible())
        self.assertFalse(button.get_visible())
        self.assertFalse(dash.get_visible())

        columns.on_unbind_updates_cell(factory, row)

    def test_clear_filters_resets_the_chip(self):
        self._apply(["APT:browser"])
        self.window.updates_only_toggle.set_active(True)

        self.window.empty_state.on_clear_filters_clicked()

        self.assertFalse(self.window.updates_only)
        self.assertFalse(self.window.updates_only_toggle.get_active())


# ---------------------------------------------------------------------------
# Cost controls (actions level, no display needed)
# ---------------------------------------------------------------------------


class UpdateCheckCostControlTests(unittest.TestCase):
    """Global budget + ``needrestart`` gating inside check_available_updates."""

    def _run(self, *, output="", interactive=False, deadline=None,
             include_restart_hints=True, apt=True):
        def _which(name):
            if name == "apt" and apt:
                return "/usr/bin/apt"
            if name == "needrestart":
                return "/usr/bin/needrestart"
            return None

        with (
            patch("appector.actions.shutil.which", side_effect=_which),
            patch(
                "appector.actions._run_command_raw",
                return_value=(0, output),
            ) as run,
            patch("appector.actions.apt_lists_age_days", return_value=0.0),
        ):
            success, result = actions.check_available_updates(
                interactive=interactive,
                deadline=deadline,
                include_restart_hints=include_restart_hints,
            )
        return success, result, run

    def test_an_expired_budget_skips_sources_with_partial_results(self):
        success, result, run = self._run(
            deadline=time.monotonic() - 1
        )

        self.assertFalse(success)
        statuses = {s["source"]: s["status"] for s in result["sources"]}
        self.assertEqual(statuses["APT"], "skipped")
        self.assertTrue(
            any("budget" in error for error in result["errors"]),
            result["errors"],
        )
        run.assert_not_called()

    def test_the_budget_bounds_but_does_not_kill_a_command(self):
        timeout = actions._budgeted_timeout(time.monotonic() + 5.5, 90)
        self.assertIn(timeout, (4, 5))

        self.assertEqual(actions._budgeted_timeout(None, 90), 90)
        self.assertIsNone(actions._budgeted_timeout(time.monotonic() - 1, 90))

    def test_the_background_path_never_runs_needrestart(self):
        # needrestart -b can take 90 s and its hints are only ever read
        # in the interactive dialog (R2 Gap 3, R1 PERF-1).
        _success, _result, run = self._run(
            output="browser/now 128.0 amd64 [upgradable from: 127.0]",
            interactive=False,
            include_restart_hints=False,
        )

        self.assertTrue(_success)
        self.assertFalse(
            any("needrestart" in str(call) for call in run.call_args_list),
            run.call_args_list,
        )

    def test_needrestart_runs_only_when_there_is_something_to_upgrade(self):
        _success, _result, run = self._run(
            output="browser/now 128.0 amd64 [upgradable from: 127.0]",
            interactive=True,
        )
        self.assertTrue(
            any("needrestart" in str(call) for call in run.call_args_list)
        )

        _success, _result, run = self._run(output="", interactive=True)
        self.assertFalse(
            any("needrestart" in str(call) for call in run.call_args_list)
        )


if __name__ == "__main__":
    unittest.main()
