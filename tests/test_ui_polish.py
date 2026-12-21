"""Tests for the optional Installed column and Debian-aware version order."""

import ast
import unittest
from pathlib import Path

from appector.models import compare_debian_versions


ROOT = Path(__file__).resolve().parents[1]
WINDOW = ROOT / "appector" / "window.py"
SCANNING = ROOT / "appector" / "ui" / "controllers" / "scanning.py"
COLUMNS = ROOT / "appector" / "ui" / "controllers" / "columns.py"
UI_STATE = ROOT / "appector" / "ui" / "ui_state.py"
CHROME = ROOT / "appector" / "ui" / "controllers" / "chrome.py"
FLOW = ROOT / "appector" / "ui" / "controllers" / "flow.py"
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
        # A-01 seam 16: the column builders moved to ColumnsController;
        # the comparator contract follows them there.
        source = _method(COLUMNS, "ColumnsController", "create_column")
        self.assertIn("Gtk.CustomSorter", source)
        self.assertIn("compare_version_items", source)

    def test_the_installed_column_is_always_shown(self):
        # The column used to be optional (a View-menu toggle backed by
        # the ui-state module and a chrome action). It is now a
        # permanent part of the main view: no menu item, no action, no
        # saved visibility state, never hidden at build time.
        source = WINDOW.read_text(encoding="utf-8")
        state_source = UI_STATE.read_text(encoding="utf-8")
        chrome_source = CHROME.read_text(encoding="utf-8")
        self.assertIn('"installed_at"', source)
        self.assertNotIn("Show installed column", source)
        self.assertNotIn(
            "installed_column.set_visible(False)", source
        )
        self.assertNotIn('"toggle-installed-column"', chrome_source)
        # Never saved or restored any more (only a stale-key cleanup
        # in restore_ui_state may still spell the key).
        self.assertNotIn('state["show_installed_column"]', state_source)
        self.assertNotIn("_set_installed_column_visible", state_source)

    def test_spinner_covers_the_whole_scan(self):
        # A-01 seam 15: the scan flow moved to ScanningController; the
        # contract (spinner up for the whole scan) follows it there.
        self.assertIn(
            "_set_scanning(True)",
            _method(SCANNING, "ScanningController", "on_reload_clicked"),
        )
        self.assertIn(
            "_set_scanning(False)",
            _method(SCANNING, "ScanningController", "populate_apps"),
        )
        self.assertIn(
            "_set_scanning(False)",
            # A-01 seam 26: crashed-worker recovery (which also stops the
            # spinner) moved to FlowController; the window only delegates.
            _method(FLOW, "FlowController", "_worker_failed"),
        )

    def test_quit_is_an_application_action(self):
        self.assertRegex(
            _method(APP, "AppectorApp", "__init__"),
            r"SimpleAction\.new\(['\"]quit['\"]",
        )
        self.assertIn('"app.quit"', WINDOW.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
