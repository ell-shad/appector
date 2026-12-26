"""Local .flatpak bundle installs (§14 N-7).

Pure manager tests: command construction through the shared gated
builder (the ``--`` terminator and the pkexec wrap come along for
free), exit-code-as-verdict (F-08), and the batch's
continue-after-failure contract. No GTK, no network, no real flatpak.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from appector.managers import flatpak


class InstallBundleTests(unittest.TestCase):
    @staticmethod
    def _bundle(directory, name="hero.flatpak"):
        path = Path(directory) / name
        path.write_bytes(b"flatpak bundle payload")
        return path

    def test_a_foreign_suffix_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hero.flatpakref"
            path.write_text("Url=https://example.com/hero.flatpakrepo")

            success, message = flatpak.install_flatpak_bundle(str(path))

        self.assertFalse(success)
        self.assertIn("Not a Flatpak bundle", message)

    def test_a_missing_file_is_refused(self):
        success, message = flatpak.install_flatpak_bundle(
            "/nonexistent/hero.flatpak"
        )

        self.assertFalse(success)
        self.assertIn("not found", message.lower())

    def test_the_command_is_the_shared_gated_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._bundle(directory)
            with (
                patch(
                    "appector.managers.flatpak.shutil.which",
                    return_value="/usr/bin/flatpak",
                ),
                patch(
                    "appector.managers.flatpak._run_command_stream",
                    return_value=(True, "Installed."),
                ) as run,
            ):
                success, message = flatpak.install_flatpak_bundle(str(path))

        self.assertTrue(success)
        self.assertEqual(message, "Installed.")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:3], ["/usr/bin/flatpak", "install", "-y"])
        # The option terminator: a bundle named "-x.flatpak" can never be
        # read as a flag, and the target is the resolved absolute path.
        self.assertIn("--", cmd)
        self.assertEqual(cmd[-2], "--")
        self.assertEqual(cmd[-1], str(path.resolve()))
        self.assertNotIn("pkexec", cmd[0])

    def test_system_scope_wraps_the_command_in_pkexec(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._bundle(directory)

            def _which(name):
                return {
                    "flatpak": "/usr/bin/flatpak",
                    "pkexec": "/usr/bin/pkexec",
                }.get(name)

            with (
                patch(
                    "appector.managers.flatpak.shutil.which", side_effect=_which
                ),
                patch(
                    "appector.managers.flatpak._run_command_stream",
                    return_value=(True, "Installed."),
                ) as run,
            ):
                success, _message = flatpak.install_flatpak_bundle(
                    str(path), user_install=False
                )

        self.assertTrue(success)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "/usr/bin/pkexec")
        self.assertIn("--system", cmd)

    def test_a_failed_install_reports_failure_not_raw_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._bundle(directory)
            with (
                patch(
                    "appector.managers.flatpak.shutil.which",
                    return_value="/usr/bin/flatpak",
                ),
                patch(
                    "appector.managers.flatpak._run_command_stream",
                    return_value=(False, "error: fatal: broken bundle"),
                ),
            ):
                success, message = flatpak.install_flatpak_bundle(str(path))

        self.assertFalse(success)
        self.assertTrue(message)
        self.assertNotEqual(message, "")

    def test_the_source_is_trashed_only_after_success(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._bundle(directory)
            with (
                patch(
                    "appector.managers.flatpak.shutil.which",
                    return_value="/usr/bin/flatpak",
                ),
                patch(
                    "appector.managers.flatpak._run_command_stream",
                    return_value=(True, "Installed."),
                ),
                patch.object(
                    flatpak,
                    "_maybe_delete_source_file",
                    side_effect=lambda p, d, m: f"{m}\ntrashed {d}",
                ) as trash,
            ):
                success, message = flatpak.install_flatpak_bundle(
                    str(path), delete_source=True
                )

        self.assertTrue(success)
        self.assertIn("trashed True", message)
        trash.assert_called_once()

    def test_a_failed_install_never_trashes_the_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._bundle(directory)
            with (
                patch(
                    "appector.managers.flatpak.shutil.which",
                    return_value="/usr/bin/flatpak",
                ),
                patch(
                    "appector.managers.flatpak._run_command_stream",
                    return_value=(False, "boom"),
                ),
                patch.object(
                    flatpak, "_maybe_delete_source_file"
                ) as trash,
            ):
                flatpak.install_flatpak_bundle(str(path), delete_source=True)

        trash.assert_not_called()


class BundleBatchTests(unittest.TestCase):
    def test_an_empty_batch_is_a_success_with_nothing_to_do(self):
        success, summary, count = flatpak.install_flatpak_bundle_batch([])

        self.assertTrue(success)
        self.assertEqual(count, 0)
        self.assertIn("Installed (0): none", summary)

    def test_one_failure_does_not_stop_the_rest(self):
        outcomes = {
            "/tmp/a.flatpak": (True, "Installed.", None),
            "/tmp/b.flatpak": (False, "error: broken", None),
            "/tmp/c.flatpak": (True, "Installed.", None),
        }
        progress = []

        def _install(path, user_install=True, output_callback=None,
                    delete_source=False):
            progress.append(path)
            success, message, _ = outcomes[path]
            return success, message

        with patch.object(
            flatpak, "install_flatpak_bundle", side_effect=_install
        ):
            success, summary, count = flatpak.install_flatpak_bundle_batch(
                ["/tmp/a.flatpak", "/tmp/b.flatpak", "/tmp/c.flatpak"]
            )

        self.assertFalse(success)
        self.assertEqual(count, 2)
        self.assertEqual(len(progress), 3)  # b failed, c still ran
        self.assertIn("Installed (2)", summary)
        self.assertIn("Failed (1)", summary)
        self.assertIn("b.flatpak: error: broken", summary)

    def test_progress_lines_name_each_step(self):
        lines = []

        with patch.object(
            flatpak,
            "install_flatpak_bundle",
            return_value=(True, "Installed."),
        ):
            flatpak.install_flatpak_bundle_batch(
                ["/tmp/hero.flatpak"],
                output_callback=lines.append,
            )

        self.assertEqual(
            lines,
            [
                "[1/1] Installing hero.flatpak…",
                "[1/1] INSTALLED hero.flatpak",
            ],
        )


if __name__ == "__main__":
    unittest.main()
