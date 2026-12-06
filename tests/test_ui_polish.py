"""Tests for the optional Installed column and Debian-aware version order."""

import ast
import unittest
from pathlib import Path

from appector.models import compare_debian_versions


ROOT = Path(__file__).resolve().parents[1]
WINDOW = ROOT / "appector" / "window.py"
APP = ROOT / "appector" / "app.py"


def _method(path, class_name, method_name):
    module = ast.parse(path.read_text(encoding="utf-8"))
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for child in node.body:
                if isinstance(child, ast.FunctionDef) and child.name == method_name:
                    return ast.unparse(child)
    raise AssertionError(f"{class_name}.{method_name} not found in {path}")


class DebianVersionOrderTests(unittest.TestCase):
    def assert_before(self, left, right):
        self.assertEqual(compare_debian_versions(left, right), -1, (left, right))
        self.assertEqual(compare_debian_versions(right, left), 1, (right, left))

    def test_numeric_segments_compare_as_numbers(self):
        self.assert_before("1.9", "1.10")
        self.assert_before("2.0", "10.0")

    def test_tilde_sorts_before_the_release(self):
        self.assert_before("1.0~rc1", "1.0")
        self.assert_before("1.0~~", "1.0~")

    def test_epoch_and_revision_are_significant(self):
        self.assert_before("1.0-1", "1.0-2")
        self.assert_before("1:9.9", "2:1.0")
        self.assert_before("1.0", "1.0-1")

    def test_missing_and_equal_versions_sort_together(self):
        self.assertEqual(compare_debian_versions("", ""), 0)
        self.assertEqual(compare_debian_versions(None, ""), 0)
        self.assertEqual(compare_debian_versions("2:1.0-3", "2:1.0-3"), 0)


class TablePolishContractTests(unittest.TestCase):
    def test_version_column_uses_the_debian_comparator(self):
        source = _method(WINDOW, "MainWindow", "create_column")
        self.assertIn("Gtk.CustomSorter", source)
        self.assertIn("compare_version_items", source)

    def test_installed_column_is_optional_and_remembered(self):
        source = WINDOW.read_text(encoding="utf-8")
        self.assertIn('"installed_at"', source)
        self.assertIn("Show installed column", source)
        self.assertIn('"toggle-installed-column"', source)
        self.assertIn('"show_installed_column"', source)

    def test_spinner_covers_the_whole_scan(self):
        self.assertIn(
            "_set_scanning(True)",
            _method(WINDOW, "MainWindow", "on_reload_clicked"),
        )
        self.assertIn(
            "_set_scanning(False)",
            _method(WINDOW, "MainWindow", "populate_apps"),
        )
        self.assertIn(
            "_set_scanning(False)",
            _method(WINDOW, "MainWindow", "_worker_failed"),
        )

    def test_quit_is_an_application_action(self):
        self.assertRegex(
            _method(APP, "AppectorApp", "__init__"),
            r"SimpleAction\.new\(['\"]quit['\"]",
        )
        self.assertIn('"app.quit"', WINDOW.read_text(encoding="utf-8"))


class MainThreadAndStateContractTests(unittest.TestCase):
    """G-01/G-08/A-05/A-08: keep blocking I/O, dead code, and state
    persistence off the wrong paths."""

    # -- G-01 -------------------------------------------------------------

    def test_flathub_check_is_never_called_from_the_render_path(self):
        source = _method(WINDOW, "MainWindow", "update_flatpak_install_dialog_state")
        self.assertNotIn("flathub_remote_exists(", source)
        self.assertIn("_flathub_remote_available(", source)
        self.assertIn("_request_flathub_remote_check(", source)

    def test_flathub_check_runs_in_a_worker(self):
        source = _method(WINDOW, "MainWindow", "_request_flathub_remote_check")
        self.assertIn("run_async(", source)
        self.assertIn("flathub_remote_exists(", source)

    def test_leftover_preview_queries_run_in_the_worker(self):
        handler = _method(
            WINDOW, "MainWindow", "on_leftover_cleanup_preview_finished"
        )
        for call in (
            "get_removal_size_estimate(",
            "get_residual_conffile_details(",
            "list_purge_backups(",
        ):
            self.assertNotIn(call, handler)
        worker = _method(WINDOW, "MainWindow", "leftover_cleanup_preview_worker")
        self.assertIn("get_removal_size_estimate(", worker)
        self.assertIn("get_residual_conffile_details(", worker)

    # -- G-08 -------------------------------------------------------------

    def test_keyboard_access_contract(self):
        source = WINDOW.read_text(encoding="utf-8")
        self.assertNotIn("set_focusable(False)", source)
        self.assertRegex(source, r"ColumnViewColumn\.new\(['\"]Mark['\"]")
        self.assertIn("_set_accessible_label(self.table_view_button", source)
        self.assertIn("_set_accessible_label(self.grid_view_button", source)

    # -- A-05 -------------------------------------------------------------

    def test_state_writers_share_one_atomic_private_writer(self):
        helper = _method(WINDOW, "MainWindow", "_write_private_json")
        self.assertIn("mkstemp(", helper)
        self.assertIn("os.replace(", helper)
        for writer in ("save_ui_state", "save_marked_keys"):
            self.assertIn(
                "_write_private_json(",
                _method(WINDOW, "MainWindow", writer),
            )

    def test_ui_state_write_failures_are_surfaced(self):
        source = _method(WINDOW, "MainWindow", "save_ui_state")
        self.assertIn("UI_STATE_SAVE_FAILED", source)

    def test_backup_keep_count_is_interpolated_not_hardcoded(self):
        source = WINDOW.read_text(encoding="utf-8")
        self.assertNotIn("newest 10", source)
        self.assertIn("RESIDUAL_PURGE_BACKUP_KEEP", source)

    # -- A-08 -------------------------------------------------------------

    def test_dead_progress_module_and_handler_are_gone(self):
        self.assertFalse((ROOT / "appector" / "progress.py").exists())
        self.assertFalse((ROOT / "appector" / "details.py").exists())
        self.assertNotIn(
            "on_confirm_batch_response",
            WINDOW.read_text(encoding="utf-8"),
        )

    # -- G-06 / CONCUR-1 -----------------------------------------------

    def test_mark_updates_use_in_place_model_changes(self):
        source = _method(WINDOW, "MainWindow", "_apply_marked_items")
        self.assertIn("list_store.get_item(", source)
        self.assertIn("item.marked =", source)
        self.assertIn("custom_filter.changed(", source)
        self.assertNotIn("rebuild_list(", source)

    def test_marked_sorter_uses_sorter_change_not_store_reset(self):
        source = _method(WINDOW, "MainWindow", "on_check_toggled")
        self.assertIn("SorterChange.DIFFERENT", source)
        self.assertNotIn("set_sorter(None)", source)

    def test_unused_i18n_module_is_removed(self):
        self.assertFalse((ROOT / "appector" / "i18n.py").exists())

    def test_flatpak_calls_import_the_manager_module_directly(self):
        source = WINDOW.read_text(encoding="utf-8")
        self.assertIn("from .managers.flatpak import (", source)

    def test_rebuild_reuses_app_items_by_identity(self):
        source = _method(WINDOW, "MainWindow", "rebuild_list")
        self.assertIn("existing_items", source)
        self.assertIn("sync_from_app(", source)
        self.assertIn("existing_items.get(key)", source)


class FlowCoordinatorTests(unittest.TestCase):
    def test_rejects_overlap_and_returns_to_idle(self):
        from appector.ui.flow_coordinator import (
            FlowBusy,
            FlowCoordinator,
            FlowState,
        )

        coordinator = FlowCoordinator()
        states = []
        coordinator._on_state_changed = states.append
        with coordinator.acquire():
            self.assertTrue(coordinator.reject_if_busy())
            with self.assertRaises(FlowBusy):
                with coordinator.acquire():
                    pass
        self.assertIs(coordinator.state, FlowState.IDLE)
        self.assertIs(states[-1], FlowState.IDLE)


class MarkedKeysStateTests(unittest.TestCase):
    def test_mark_many_is_idempotent_and_reports_added_keys(self):
        from appector.mark_state import MarkedKeys

        marks = MarkedKeys(["APT::vim"])
        added = marks.mark_many(["APT::vim", "Snap::firefox"])
        self.assertEqual(added, {"Snap::firefox"})
        self.assertIn("APT::vim", marks)

    def test_unmark_many_is_idempotent_and_reports_removed_keys(self):
        from appector.mark_state import MarkedKeys

        marks = MarkedKeys(["APT::vim", "Snap::firefox"])
        removed = marks.unmark_many(["APT::vim", "Flatpak::org.demo"])
        self.assertEqual(removed, {"APT::vim"})
        self.assertEqual(set(marks), {"Snap::firefox"})


class AsyncOperationResultTests(unittest.TestCase):
    def test_operation_result_is_a_stable_terminal_shape(self):
        from appector.ui.tasks import OpResult

        result = OpResult(
            status="failed",
            message="APT failed",
            details={"stderr": "lock busy"},
            exit_code=100,
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 100)


if __name__ == "__main__":
    unittest.main()
