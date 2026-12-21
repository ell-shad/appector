"""Auto-scheduled inventory backups (roadmap Phase 6, item 4).

Covers the opt-in scheduling gate, the destination/retention behaviour and
the worker that writes a scheduled backup. The timer itself is GLib's;
these tests assert what the controller arms and what it writes, without
running a main loop. Nothing here needs a display.
"""

import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from appector import settings

try:
    import gi

    gi.require_version("GLib", "2.0")
    gi.require_version("Gtk", "4.0")

    # The controller imports gi at module level: keep it inside the guard
    # so this module still imports on runners without python3-gi.
    from appector.ui.controllers import auto_backup as module
    from appector.ui.controllers.auto_backup import (
        AUTO_BACKUP_PREFIX,
        RETRY_SECONDS,
        AutoBackupController,
        auto_backup_name,
    )

    GLIB_AVAILABLE = True
except Exception:
    GLIB_AVAILABLE = False


def _app():
    return SimpleNamespace(
        manager="APT",
        package_id="firefox",
        name="Firefox",
        version="1:141.0-1",
        source="ubuntu-noble",
        installation="",
        exec_name="firefox",
        is_gui_app=True,
        category="Internet",
        installed_at="2026-11-02",
        removal_paths=[],
        update_info="",
    )


def _window(flow=None):
    window = Mock()
    window.coordinator = SimpleNamespace(flow=flow)
    window.current_apps = [_app()]
    window.marked_keys = set()
    window.show_toast = Mock()
    return window


@unittest.skipUnless(GLIB_AVAILABLE, "GLib (python3-gi) is not available")
class AutoBackupNameTests(unittest.TestCase):
    def test_the_name_uses_the_retention_prefix_and_a_timestamp(self):
        name = auto_backup_name(datetime(2026, 12, 20, 13, 45, 6,
                                         tzinfo=timezone.utc))
        self.assertTrue(name.startswith(AUTO_BACKUP_PREFIX))
        self.assertTrue(name.endswith(".json"))
        self.assertIn("20261220-134506", name)

    def test_two_names_on_the_same_day_do_not_collide(self):
        first = auto_backup_name(datetime(2026, 12, 20, 1, 0, 0,
                                          tzinfo=timezone.utc))
        second = auto_backup_name(datetime(2026, 12, 20, 1, 0, 1,
                                           tzinfo=timezone.utc))
        self.assertNotEqual(first, second)


@unittest.skipUnless(GLIB_AVAILABLE, "GLib (python3-gi) is not available")
class AutoBackupControllerTests(unittest.TestCase):
    def setUp(self):
        state_home = tempfile.TemporaryDirectory()
        self.addCleanup(state_home.cleanup)
        self.state_home = state_home.name
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": self.state_home})
        patcher.start()
        self.addCleanup(patcher.stop)
        settings.reset()
        self.addCleanup(settings.reset)

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.backup_dir = Path(scratch.name)
        settings.update(auto_backup_dir=str(self.backup_dir))

        self.window = _window()
        self.controller = AutoBackupController(self.window)

    # -- scheduling gate -------------------------------------------------

    def test_no_timer_is_armed_while_the_setting_is_off(self):
        settings.update(auto_backup=False)
        self.controller.schedule()
        self.assertIsNone(self.controller._source_id)

    def test_a_timer_is_armed_when_the_setting_is_on(self):
        settings.update(auto_backup=True)
        self.controller.schedule()
        self.assertIsNotNone(self.controller._source_id)
        self.controller.cancel()
        self.assertIsNone(self.controller._source_id)

    def test_running_while_busy_does_not_arm_a_second_backup(self):
        settings.update(auto_backup=True)
        self.controller._in_flight = True
        with patch.object(module.GLib, "timeout_add_seconds") as arm:
            self.controller.schedule()
        arm.assert_not_called()
        self.assertIsNone(self.controller._source_id)

    def test_a_busy_gate_retries_instead_of_running(self):
        settings.update(auto_backup=True)
        self.window.coordinator.flow = object()  # a live operation owns it
        armed = []
        with patch.object(
            module.GLib, "timeout_add_seconds",
            side_effect=lambda delay, callback: armed.append(delay) or 7,
        ):
            result = self.controller._run()
        self.assertEqual(result, module.GLib.SOURCE_REMOVE)
        self.assertEqual(armed, [RETRY_SECONDS])
        self.assertEqual(self.controller._source_id, 7)
        self.assertFalse(self.controller._in_flight)

    def test_the_toggle_going_off_cancels_a_pending_run(self):
        settings.update(auto_backup=True)
        self.controller.schedule()
        self.assertIsNotNone(self.controller._source_id)
        settings.update(auto_backup=False)
        self.controller._run()
        # The timer fired, saw the setting off, and did not start a backup.
        self.assertFalse(self.controller._in_flight)
        self.assertIsNone(self.controller._source_id)

    # -- the backup itself -------------------------------------------------

    def test_the_worker_writes_a_retention_matching_file(self):
        path, count = self.controller._backup_worker()

        self.assertTrue(path.is_file())
        self.assertTrue(path.name.startswith(AUTO_BACKUP_PREFIX))
        self.assertEqual(count, 1)
        self.assertEqual(self.controller._in_flight, False)

    def test_retention_keeps_only_the_newest_and_ignores_other_files(self):
        old = self.backup_dir / f"{AUTO_BACKUP_PREFIX}20260101-000000.json"
        new = self.backup_dir / f"{AUTO_BACKUP_PREFIX}20260102-000000.json"
        manual = self.backup_dir / "appector-backup-20260103.json"
        for path in (old, new, manual):
            path.write_text("{}", encoding="utf-8")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        settings.update(auto_backup_keep=1)

        self.controller._prune_retention(str(self.backup_dir))

        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        # Manual backups are never touched by the scheduled retention.
        self.assertTrue(manual.exists())

    def test_retention_of_zero_keeps_everything(self):
        first = self.backup_dir / f"{AUTO_BACKUP_PREFIX}20260101-000000.json"
        second = self.backup_dir / f"{AUTO_BACKUP_PREFIX}20260102-000000.json"
        for path in (first, second):
            path.write_text("{}", encoding="utf-8")
        settings.update(auto_backup_keep=0)

        self.controller._prune_retention(str(self.backup_dir))

        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    # -- the finish handler -------------------------------------------------

    def test_finished_rearms_and_toasts(self):
        settings.update(auto_backup=True)
        path = self.backup_dir / auto_backup_name()
        path.write_text("{}", encoding="utf-8")
        self.controller._in_flight = True

        self.controller._finished((path, 3))

        self.assertFalse(self.controller._in_flight)
        self.window.show_toast.assert_called_once()
        self.assertIn("3 app(s)", self.window.show_toast.call_args.args[0])
        # Rearmed against the fresh settings.
        self.assertIsNotNone(self.controller._source_id)
        self.controller.cancel()

    def test_an_unexpected_result_is_treated_as_a_failure(self):
        settings.update(auto_backup=True)
        self.controller._in_flight = True
        self.controller._finished("not a tuple")
        self.assertFalse(self.controller._in_flight)
        self.window.show_toast.assert_not_called()
        self.controller.cancel()

    def test_start_records_the_timestamp_and_runs_off_the_main_loop(self):
        settings.update(auto_backup=True)
        before = time.time()
        ran = []

        def fake_run_async(task, on_done=None, on_error=None, *, name="task"):
            ran.append(name)
            on_done((self.backup_dir / auto_backup_name(), 1))

        with patch.object(module, "run_async", side_effect=fake_run_async):
            self.controller._start()

        self.assertEqual(ran, ["auto-backup"])
        self.assertGreaterEqual(settings.current()["last_auto_backup"], before)
        self.assertFalse(self.controller._in_flight)


if __name__ == "__main__":
    unittest.main()
