import ast
import unittest
from collections import defaultdict
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class SourceIntegrityTests(unittest.TestCase):
    def test_window_classes_do_not_redefine_methods(self):
        source_path = ROOT / "appector" / "window.py"
        module = ast.parse(source_path.read_text(encoding="utf-8"))

        for node in ast.walk(module):
            if not isinstance(node, ast.ClassDef):
                continue
            methods = defaultdict(list)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods[child.name].append(child.lineno)
            duplicates = {
                name: lines for name, lines in methods.items() if len(lines) > 1
            }
            self.assertEqual(duplicates, {}, f"Duplicate methods in {node.name}")

    def test_every_blocking_removal_offers_a_cancel_dialog(self):
        """A confirm handler may block closing only if it opens a Cancel UI.

        Blocking close without a cancellable dialog leaves the user with a
        modal they can neither stop nor dismiss, which is exactly the trap
        the non-APT flow had before it got its own progress dialog.
        """
        module = ast.parse(
            (ROOT / "appector" / "ui" / "details_window.py").read_text(
                encoding="utf-8"
            )
        )
        blocking = []
        dialog_parents = []

        def walk(node, enclosing=""):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                enclosing = f"{enclosing}.{node.name}" if enclosing else node.name
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "set_can_close"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value is False
                ):
                    blocking.append(enclosing)
                if isinstance(func, ast.Name) and func.id == "TaskProgressDialog":
                    dialog_parents.append(enclosing.rsplit(".", 1)[0])
            for child in ast.iter_child_nodes(node):
                walk(child, enclosing)

        walk(module)
        self.assertTrue(blocking, "no removal flow blocks closing any more")
        for name in blocking:
            parent = name.rsplit(".", 1)[0]
            self.assertIn(
                parent,
                dialog_parents,
                f"{name} blocks closing without opening a cancellable dialog",
            )
        self.assertIn("show_non_apt_confirm", dialog_parents)
        self.assertIn("on_apt_simulation_finished", dialog_parents)

    def test_helpers_are_not_duplicated_across_modules(self):
        """F16: shared helpers had up to three copies in the codebase.

        These names are single-source-of-truth utilities: package-name
        validation/dedup, APT simulation parsing, and list formatting. A new
        definition in any module means a divergence waiting to happen, so each
        must be defined exactly once across the whole package (re-exports of
        a single canonical module are fine).
        """
        single_definition_names = {
            "SAFE_PACKAGE_ID_RE",
            "_deduplicate_package_ids",
            "_split_safe_package_ids",
            "_parse_apt_simulation_removed_packages",
            "_format_package_list",
        }
        definitions = defaultdict(list)

        for path in sorted((ROOT / "appector").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name in single_definition_names:
                        definitions[node.name].append(f"{path.name}:{node.lineno}")
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Name)
                            and target.id in single_definition_names
                            and not isinstance(node.value, (ast.Attribute, ast.Name))
                        ):
                            # A fresh definition (call, comprehension, ...),
                            # not a re-export of another module's object.
                            definitions[target.id].append(
                                f"{path.name}:{node.lineno}"
                            )

        duplicated = {
            name: locations
            for name, locations in definitions.items()
            if len(locations) > 1
        }
        self.assertEqual(
            duplicated,
            {},
            f"Helpers re-defined instead of imported: {duplicated}",
        )

    def test_no_message_dialog_is_constructed_anywhere(self):
        """G-09: every message dialog is an ``Adw.AlertDialog``.

        ``Gtk.MessageDialog`` had four constructions (main window
        show_message, the update report, the confirm fallback, the details
        result) with four different button/response conventions; the
        package requires libadwaita >= 1.5, so the alerts are uniform and
        the Gtk variant is dead weight. This pins the whole package, not
        just the four known sites.
        """
        offenders = []
        for path in sorted((ROOT / "appector").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "MessageDialog"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "Gtk"
                ):
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(
            offenders,
            [],
            f"Gtk.MessageDialog constructions (use Adw.AlertDialog): {offenders}",
        )


if __name__ == "__main__":
    unittest.main()
