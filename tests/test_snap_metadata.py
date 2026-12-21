"""F-05: snaps are classified from snap.yaml apps, not from name prefixes."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from appector import scanners, snap_meta


CALCULATOR_YAML = """\
name: gnome-calculator
version: 46.1
summary: GNOME Calculator
apps:
  gnome-calculator:
    command: usr/bin/gnome-calculator
    common-id: org.gnome.Calculator
    desktop: usr/share/applications/org.gnome.Calculator.desktop
"""

THEMES_YAML = """\
name: gtk-common-themes
version: 0.1
apps: {}
"""

CLI_YAML = """\
name: docker
version: 24.0.5
apps:
  docker:
    command: bin/docker
    plugs:
      - docker-executable
  dockerd:
    command: bin/dockerd
    daemon: simple
"""

DAEMON_AND_DESKTOP_YAML = """\
name: mixed
apps:
  'mixed-app':
    command: bin/mixed
    desktop: meta/gui/mixed.desktop
  mixed-daemon:
    command: bin/mixedd
    daemon: forking
"""

THUNDERBIRD_YAML = """\
name: thunderbird
version: 162.0-1
apps:
  thunderbird:
    command: thunderbird.launcher
"""

VISIBLE_DESKTOP = """\
[Desktop Entry]
Type=Application
Name=Thunderbird Mail
Exec=thunderbird %u
"""

HIDDEN_DESKTOP = """\
[Desktop Entry]
Type=Application
Name=Prompting Client
Exec=prompting-client-daemon
NoDisplay=true
"""

MESA_YAML = """\
name: mesa-2404
version: 25.2.8
apps:
  component-monitor:
    command: bin/component-monitor
    daemon: simple
"""


class SnapYamlParserTests(unittest.TestCase):
    def test_desktop_entry_is_detected(self):
        metadata = snap_meta.SnapMetadata(
            snap_meta.parse_snap_apps(CALCULATOR_YAML)
        )
        self.assertTrue(metadata.has_apps)
        self.assertTrue(metadata.has_desktop_entry)
        self.assertEqual(
            snap_meta.classify_snap(metadata),
            ("Apps", True, "Detected from snap list"),
        )

    def test_empty_apps_block_is_a_component(self):
        metadata = snap_meta.SnapMetadata(snap_meta.parse_snap_apps(THEMES_YAML))
        self.assertFalse(metadata.has_apps)
        self.assertFalse(metadata.has_desktop_entry)
        self.assertEqual(
            snap_meta.classify_snap(metadata),
            ("Component", False, "Snap component (no apps declared)"),
        )

    def test_apps_without_desktop_are_cli_tools(self):
        metadata = snap_meta.SnapMetadata(snap_meta.parse_snap_apps(CLI_YAML))
        self.assertTrue(metadata.has_apps)
        self.assertFalse(metadata.has_desktop_entry)
        category, is_gui, details = snap_meta.classify_snap(metadata)
        self.assertEqual(category, "Other")
        self.assertFalse(is_gui)
        self.assertIn("CLI-only", details)

    def test_nested_lists_do_not_hide_the_desktop_entry(self):
        metadata = snap_meta.SnapMetadata(
            snap_meta.parse_snap_apps(DAEMON_AND_DESKTOP_YAML)
        )
        self.assertEqual(len(metadata.apps), 2)
        self.assertTrue(metadata.has_desktop_entry)

    def test_unknown_metadata_keeps_the_snap_visible(self):
        self.assertEqual(
            snap_meta.classify_snap(None),
            ("Apps", True, "Detected from snap list"),
        )

    def test_flow_style_apps_are_not_guessed(self):
        self.assertEqual(
            snap_meta.parse_snap_apps("name: x\napps: {a: {command: b}}\n"), {}
        )

    def test_snap_name_cannot_escape_the_metadata_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "evil").mkdir()
            self.assertIsNone(snap_meta.snap_yaml_path("../evil", [root]))

    def test_unreadable_metadata_is_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertIsNone(
                snap_meta.read_snap_metadata("not-there", roots=[root])
            )

    def test_a_visible_meta_gui_desktop_entry_marks_a_gui_app(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            meta = root / "thunderbird" / "current" / "meta"
            (meta / "gui").mkdir(parents=True)
            (meta / "snap.yaml").write_text(THUNDERBIRD_YAML, encoding="utf-8")
            (meta / "gui" / "thunderbird.desktop").write_text(
                VISIBLE_DESKTOP, encoding="utf-8"
            )

            metadata = snap_meta.read_snap_metadata(
                "thunderbird", roots=[root]
            )

        self.assertTrue(metadata.has_desktop_entry)
        self.assertEqual(
            snap_meta.classify_snap(metadata),
            ("Apps", True, "Detected from snap list"),
        )

    def test_a_nodisplay_meta_gui_desktop_entry_stays_cli_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            meta = root / "prompting-client" / "current" / "meta"
            (meta / "gui").mkdir(parents=True)
            (meta / "snap.yaml").write_text(THUNDERBIRD_YAML, encoding="utf-8")
            (meta / "gui" / "daemon.desktop").write_text(
                HIDDEN_DESKTOP, encoding="utf-8"
            )

            metadata = snap_meta.read_snap_metadata(
                "prompting-client", roots=[root]
            )

        self.assertFalse(metadata.has_desktop_entry)
        self.assertEqual(
            snap_meta.classify_snap(metadata)[0:2], ("Other", False)
        )

    def test_a_daemon_only_snap_is_a_component(self):
        metadata = snap_meta.SnapMetadata(
            snap_meta.parse_snap_apps(MESA_YAML)
        )
        category, is_gui, details = snap_meta.classify_snap(metadata)
        self.assertEqual(category, "Component")
        self.assertFalse(is_gui)
        self.assertIn("daemon-only", details)


class SnapScanClassificationTests(unittest.TestCase):
    """The scanner end to end, with a fake snap list and a fake /snap tree."""

    HEADER = "Name  Version  Rev  Tracking  Publisher  Notes"

    def _snap_list(self, *rows):
        return "\n".join([self.HEADER, *rows]) + "\n"

    def _write_meta(self, root, name, text):
        path = root / name / "current" / "meta" / "snap.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _scan(self, metadata_root, snap_list):
        with (
            patch.object(
                scanners.subprocess,
                "check_output",
                return_value=snap_list,
            ),
            patch.object(scanners, "find_snap_icon", return_value=""),
            patch.object(scanners, "get_snap_install_dates", return_value={}),
            patch.object(snap_meta, "SNAP_META_ROOTS", (metadata_root,)),
        ):
            return {app.package_id: app for app in scanners.scan_snap()}

    def test_gnome_calculator_is_an_app_not_a_component(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "gnome-calculator", CALCULATOR_YAML)
            apps = self._scan(
                root,
                self._snap_list(
                    "gnome-calculator  46.1  123  latest/stable  Canonical  -"
                ),
            )
        app = apps["gnome-calculator"]
        self.assertEqual(app.category, "Apps")
        self.assertTrue(app.is_gui_app)

    def test_runtime_snap_without_apps_is_a_component(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "gnome-46-2404", THEMES_YAML)
            apps = self._scan(
                root,
                self._snap_list(
                    "gnome-46-2404  46.0  120  latest/stable  Canonical  -"
                ),
            )
        app = apps["gnome-46-2404"]
        self.assertEqual(app.category, "Component")
        self.assertFalse(app.is_gui_app)

    def test_cli_snap_moves_to_system_items(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "docker", CLI_YAML)
            apps = self._scan(
                root,
                self._snap_list(
                    "docker  24.0.5  1234  latest/stable  Docker  -"
                ),
            )
        app = apps["docker"]
        self.assertFalse(app.is_gui_app)
        self.assertEqual(app.category, "Other")

    def test_missing_metadata_keeps_the_snap_visible(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apps = self._scan(
                root,
                self._snap_list(
                    "hello-world  1.0  1  latest/stable  Canonical  -"
                ),
            )
        app = apps["hello-world"]
        self.assertTrue(app.is_gui_app)
        self.assertEqual(app.category, "Apps")

    def test_runtime_skip_list_still_wins(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "core22", THEMES_YAML)
            apps = self._scan(
                root,
                self._snap_list(
                    "core22  20240918  1661  latest/stable  Canonical  base"
                ),
            )
        self.assertEqual(apps, {})

    def test_snap_with_only_meta_gui_desktop_is_a_gui_app(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "thunderbird", THUNDERBIRD_YAML)
            gui = root / "thunderbird" / "current" / "meta" / "gui"
            gui.mkdir(parents=True)
            (gui / "thunderbird.desktop").write_text(
                VISIBLE_DESKTOP, encoding="utf-8"
            )
            apps = self._scan(
                root,
                self._snap_list(
                    "thunderbird  162.0  123  latest/stable  Canonical  -"
                ),
            )
        app = apps["thunderbird"]
        self.assertEqual(app.category, "Apps")
        self.assertTrue(app.is_gui_app)

    def test_daemon_only_snap_is_a_component_in_the_scan(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_meta(root, "mesa-2404", MESA_YAML)
            apps = self._scan(
                root,
                self._snap_list(
                    "mesa-2404  25.2.8  42  latest/stable  Canonical  -"
                ),
            )
        app = apps["mesa-2404"]
        self.assertEqual(app.category, "Component")
        self.assertFalse(app.is_gui_app)


if __name__ == "__main__":
    unittest.main()
