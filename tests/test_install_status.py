"""F-08: exit codes and structured install status, not output wording."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from appector.managers import appimage, flatpak


APPIMAGE_HEADER = (
    b"\x7fELF"
    + b"\x00" * 4
    + b"\x02"  # AppImage type 2 marker at offset 8
    + b"\x00" * (appimage.APPIMAGE_HEADER_SIZE - 9)
)


def _appimage_source(root, name="Demo.AppImage"):
    source = root / "Downloads" / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(APPIMAGE_HEADER + b"payload")
    return source


class AppImageInstallStatusTests(unittest.TestCase):
    def test_install_reports_structured_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _appimage_source(root)
            with patch.object(Path, "home", return_value=root):
                first = appimage.install_appimage(str(source))
                second = appimage.install_appimage(str(source))

        self.assertEqual(first.status, appimage.APPIMAGE_STATUS_INSTALLED)
        self.assertTrue(first.ok)
        self.assertFalse(first.already_installed)
        self.assertEqual(
            second.status, appimage.APPIMAGE_STATUS_ALREADY_INSTALLED
        )
        self.assertTrue(second.ok)
        self.assertTrue(second.already_installed)

    def test_failure_is_a_status_not_a_message_prefix(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "NotAnApp.AppImage"
            fake.write_bytes(b"\x7fELF" + b"\x00" * 200)
            with patch.object(Path, "home", return_value=root):
                result = appimage.install_appimage(str(fake))

        self.assertEqual(result.status, appimage.APPIMAGE_STATUS_FAILED)
        self.assertFalse(result.ok)
        self.assertFalse(result.already_installed)

    def test_batch_classifies_by_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = _appimage_source(root)
            with patch.object(Path, "home", return_value=root):
                appimage.install_appimage(str(source))
                ok, summary, count = appimage.install_appimage_batch(
                    [str(source)]
                )

        self.assertTrue(ok)
        self.assertIn("Already installed (1)", summary)
        self.assertEqual(count, 1)


class FlatpakExitCodeTests(unittest.TestCase):
    """A non-zero install stays a failure even if its output says otherwise."""

    def test_nonzero_install_is_not_reclassified_by_output_wording(self):
        with (
            patch.object(flatpak, "flathub_remote_exists", return_value=True),
            patch.object(flatpak, "_flatpak_is_installed", return_value=False),
            patch.object(
                flatpak.shutil, "which", return_value="/usr/bin/flatpak"
            ),
            patch.object(
                flatpak,
                "_run_command_stream",
                return_value=(False, "error: org.example.App already installed"),
            ) as run,
        ):
            ok, message = flatpak.install_flatpak_app_id("org.example.App")

        self.assertTrue(run.called)
        self.assertFalse(ok)
        self.assertIn("already installed", message)

    def test_info_precheck_short_circuits_the_install(self):
        with (
            patch.object(flatpak, "flathub_remote_exists", return_value=True),
            patch.object(flatpak, "_flatpak_is_installed", return_value=True),
            patch.object(flatpak, "_run_command_stream") as run,
        ):
            ok, message = flatpak.install_flatpak_app_id("org.example.App")

        self.assertFalse(run.called, "an installed app must not be installed again")
        self.assertTrue(ok)
        self.assertEqual(message, "Already installed: org.example.App")

    def test_batch_uses_the_info_precheck_for_its_summary(self):
        calls = []

        def fake_installed(app_id, user_install, runtime=False):
            calls.append((app_id, user_install, runtime))
            return True

        with (
            patch.object(flatpak, "flathub_remote_exists", return_value=True),
            patch.object(flatpak, "_flatpak_is_installed", side_effect=fake_installed),
            patch.object(flatpak, "_run_command_stream") as run,
        ):
            ok, summary, count = flatpak.install_flatpak_app_id_batch(
                ["org.example.App"], user_install=True
            )

        self.assertFalse(run.called)
        self.assertTrue(ok)
        self.assertIn("Already installed", summary)
        self.assertEqual(count, 1)
        self.assertIn(("org.example.App", True, False), calls)


class FlatpakRefPrecheckTests(unittest.TestCase):
    def _ref_file(self, root):
        ref = root / "org.example.App.flatpakref"
        ref.write_text(
            "[Flatpak Ref]\n"
            "Name=org.example.App\n"
            "Branch=stable\n"
            "Url=https://dl.flathub.org/repo/\n",
            encoding="utf-8",
        )
        return ref

    def test_installed_ref_is_reported_without_running_flatpak(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = self._ref_file(Path(temporary))
            with (
                patch.object(flatpak, "_flatpak_is_installed", return_value=True),
                patch.object(flatpak, "_install_flatpak_location") as install,
            ):
                ok, message = flatpak.install_flatpak_ref_file(str(ref))

        self.assertFalse(install.called)
        self.assertTrue(ok)
        self.assertEqual(message, "Already installed: org.example.App")

    def test_nonzero_ref_install_is_not_flipped_by_output_wording(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = self._ref_file(Path(temporary))
            with (
                patch.object(flatpak, "_flatpak_is_installed", return_value=False),
                patch.object(
                    flatpak,
                    "_install_flatpak_location",
                    return_value=(False, "error: already installed"),
                ),
            ):
                ok, message = flatpak.install_flatpak_ref_file(str(ref))

        self.assertFalse(ok)
        self.assertIn("already installed", message)

    def test_runtime_refs_use_the_runtime_precheck(self):
        with tempfile.TemporaryDirectory() as temporary:
            ref = Path(temporary) / "org.example.Platform.flatpakref"
            ref.write_text(
                "Name=org.example.Platform\n"
                "IsRuntime=true\n"
                "Url=https://dl.flathub.org/repo/\n",
                encoding="utf-8",
            )
            with patch.object(
                flatpak, "_flatpak_is_installed", return_value=True
            ) as installed:
                flatpak.flatpakref_installed(ref, user_install=True)

        installed.assert_called_once_with(
            "org.example.Platform", True, True
        )


if __name__ == "__main__":
    unittest.main()
