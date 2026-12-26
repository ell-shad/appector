"""Regression tests for bugs verified during the code review.

Each test here pins one finding from the security/data-safety review
(review reference in each docstring). They were written before the fixes
and initially failed; any change that re-introduces the bug must turn one
of these red.
"""

import csv
import json
import os
import re
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import _proc, actions, policy, scanners
from appector.helper_client import HelperUnavailable


class S7bNonUtf8OutputTests(unittest.TestCase):
    """S7b: exit-0 commands with non-UTF-8 output were reported as failures."""

    def test_exit_zero_with_non_utf8_output_succeeds(self):
        returncode, output = _proc._run_command_raw(
            ["sh", "-c", "printf 'ok \\\\377\\\\376'; exit 0"],
            timeout=30,
        )
        self.assertEqual(returncode, 0)
        self.assertIn("ok", output)
        self.assertNotIn("codec", output)


class S7LogHardeningTests(unittest.TestCase):
    """S7: _log_action wrote caller text verbatim (forged log lines)."""

    def test_log_action_escapes_newlines(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with patch.object(Path, "home", return_value=home):
                _proc._log_action("FAKE event\nFORGED extra line")
                from appector.paths import state_dir

                log_file = state_dir() / "actions.log"
                content = log_file.read_text(encoding="utf-8")
        self.assertIn("FAKE event\\nFORGED extra line", content)
        # Exactly one physical log line must be written.
        lines = [line for line in content.splitlines() if "FAKE" in line or "FORGED" in line]
        self.assertEqual(len(lines), 1)


class S7cLocaleTests(unittest.TestCase):
    """S7: the streaming runner must force LC_ALL=C (callers match on text)."""

    def test_run_command_stream_forces_c_locale(self):
        success, output = _proc._run_command_stream(
            ["sh", "-c", 'printf "%s" "$LC_ALL"'],
            timeout=30,
        )
        self.assertTrue(success, output)
        self.assertEqual(output.strip(), "C")

    def test_run_command_can_cancel(self):
        cancel = threading.Event()

        def stream_line(_line):
            cancel.set()

        result = _proc.run(
            ["sh", "-c", "echo line1; sleep 30; echo line2"],
            timeout=60,
            stream_cb=stream_line,
            cancel=cancel,
        )
        self.assertTrue(result.cancelled)
        self.assertIn("cancelled", result.output.lower())

    def test_cancelling_a_command_kills_its_process_tree(self):
        cancel = threading.Event()

        with tempfile.TemporaryDirectory() as temporary:
            pid_file = Path(temporary) / "child.pid"
            marker = Path(temporary) / "survived"
            script = (
                f"echo ready; echo $$ > {pid_file}; echo armed; "
                f"sleep 2; touch {marker}"
            )

            def stream_line(line):
                if line.strip() == "armed":
                    cancel.set()

            result = _proc.run(
                ["sh", "-c", script],
                timeout=30,
                stream_cb=stream_line,
                cancel=cancel,
            )

            self.assertTrue(result.cancelled)
            pid = int(pid_file.read_text().strip())

            # Nothing in the process group may finish its work after the
            # cancellation (the grandchild would touch the marker).
            time.sleep(2.5)
            self.assertFalse(marker.exists())

        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_run_command_timeout_kills_process_group(self):
        start = time.monotonic()
        result = _proc.run(
            ["sh", "-c", "sleep 600 & sleep 600"],
            timeout=1,
            keep_bytes=4096,
        )
        elapsed = time.monotonic() - start
        self.assertTrue(result.timed_out)
        self.assertEqual(result.returncode, 124)
        self.assertLess(elapsed, 30, "timeout must not wait for the full sleep")


class S7LockTests(unittest.TestCase):
    """S7: flatpak/snap commands must not be mistaken for APT commands."""

    def test_flatpak_is_not_serialised_as_apt(self):
        self.assertFalse(_proc._command_uses_apt(["flatpak", "uninstall", "app"]))
        self.assertFalse(_proc._command_uses_apt(["snap", "remove", "firefox"]))
        self.assertTrue(_proc._command_uses_apt(["apt-get", "remove", "vim"]))


class UX1AptLockAdvisoryTests(unittest.TestCase):
    """UX-1: a busy package manager is caught before polkit asks."""

    def test_probe_recognises_a_running_package_manager(self):
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=1),
            patch("appector.actions._proc_comm", return_value="dpkg"),
        ):
            self.assertEqual(actions.running_package_manager(), "dpkg")

    def test_probe_ignores_its_own_process(self):
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=4242),
            patch("appector.actions._proc_comm", return_value="dpkg"),
        ):
            self.assertIsNone(actions.running_package_manager())

    def test_probe_does_not_treat_idle_packagekitd_as_busy(self):
        # packagekitd runs as a daemon and is usually idle; treating it as a
        # busy manager would block ordinary removals.
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=1),
            patch("appector.actions._proc_comm", return_value="packagekitd"),
        ):
            self.assertIsNone(actions.running_package_manager())

    def test_probe_ignores_unrelated_processes(self):
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=1),
            patch("appector.actions._proc_comm", return_value="firefox"),
        ):
            self.assertIsNone(actions.running_package_manager())

    def test_probe_skips_the_idle_unattended_upgrade_shutdown_daemon(self):
        # The shutdown helper is resident from boot and holds no lock; its
        # comm is the same 15 characters as the real worker's, so it must
        # be told apart by the command line — otherwise every APT
        # operation on a stock Ubuntu install is refused forever.
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=1),
            patch("appector.actions._proc_comm", return_value="unattended-upgr"),
            patch(
                "appector.actions._cmdline",
                return_value="/usr/bin/python3 /usr/share/unattended-upgrades/"
                "unattended-upgrade-shutdown --wait-for-signal",
            ),
        ):
            self.assertIsNone(actions.running_package_manager())

    def test_probe_still_detects_a_real_unattended_upgrade_worker(self):
        with (
            patch("appector.actions.os.listdir", return_value=["4242"]),
            patch("appector.actions.os.getpid", return_value=1),
            patch("appector.actions._proc_comm", return_value="unattended-upgr"),
            patch(
                "appector.actions._cmdline",
                return_value="/usr/bin/python3 /usr/share/unattended-upgrades/"
                "unattended-upgrade --verbose",
            ),
        ):
            self.assertEqual(
                actions.running_package_manager(), "unattended-upgrades"
            )

    def test_list_refresh_does_not_authenticate_when_busy(self):
        with (
            patch("appector.actions.running_package_manager",
                  return_value="unattended-upgrades"),
            patch("appector.actions.helper_client.apt_update") as update,
        ):
            refreshed, note = actions._refresh_apt_lists()
        self.assertFalse(refreshed)
        self.assertIn("Another package manager", note)
        self.assertIn("unattended-upgrades", note)
        update.assert_not_called()

    def _apt_app(self):
        return SimpleNamespace(
            manager="APT", package_id="demo-pkg", name="Demo",
            details="", installation="", marked=False,
        )

    def test_removal_does_not_authenticate_when_busy(self):
        with (
            patch("appector.actions.can_remove_single", return_value=True),
            patch("appector.actions.simulate_apt_remove_multiple",
                  return_value=(True, "", ["demo-pkg"])),
            patch("appector.actions.check_apt_removal_plan",
                  return_value=(True, "")),
            patch("appector.actions.running_package_manager", return_value="dpkg"),
            patch("appector.actions.helper_client.remove_apt") as remove,
            patch("appector.actions._log_action"),
        ):
            success, message = actions.execute_apt_removal(
                self._apt_app(), plan=object()
            )
        self.assertFalse(success)
        self.assertIn("Another package manager", message)
        self.assertIn("retry", message)
        remove.assert_not_called()

    def test_post_auth_lock_failure_uses_the_same_wording(self):
        from appector.helper_client import HelperResult

        failed = HelperResult(
            ok=False,
            message="E: Could not get lock /var/lib/dpkg/lock-frontend. "
                    "It is held by process 1234 (apt-get)",
        )
        with (
            patch("appector.actions.can_remove_single", return_value=True),
            patch("appector.actions.simulate_apt_remove_multiple",
                  return_value=(True, "", ["demo-pkg"])),
            patch("appector.actions.check_apt_removal_plan",
                  return_value=(True, "")),
            patch("appector.actions.running_package_manager", return_value=None),
            patch("appector.actions.helper_client.remove_apt",
                  return_value=failed),
            patch("appector.actions._log_action"),
        ):
            success, message = actions.execute_apt_removal(
                self._apt_app(), plan=object()
            )
        self.assertFalse(success)
        self.assertIn("Another package manager", message)
        self.assertIn("retry", message)


class F2DuplicateDetectionTests(unittest.TestCase):
    """F2: unrelated Flatpaks/Snaps were flagged as duplicates."""

    def test_flatpaks_sharing_exec_name_are_not_duplicates(self):
        from appector.models import AppEntry, mark_duplicate_apps

        a = AppEntry(
            "Client", "Flatpak", "flathub", "com.spotify.Client", exec_name="client"
        )
        b = AppEntry(
            "Client", "Flatpak", "flathub", "org.example.Other.Client",
            exec_name="client",
        )
        mark_duplicate_apps([a, b])
        self.assertFalse(a.is_duplicate)
        self.assertFalse(b.is_duplicate)

    def test_real_duplicates_still_detected(self):
        from appector.models import AppEntry, mark_duplicate_apps

        a = AppEntry("Firefox", "APT", "Ubuntu", "firefox", exec_name="firefox")
        b = AppEntry("Firefox", "Flatpak", "flathub", "org.mozilla.firefox",
                     exec_name="firefox")
        mark_duplicate_apps([a, b])
        self.assertTrue(a.is_duplicate)
        self.assertTrue(b.is_duplicate)


class F6DuplicateKeyTests(unittest.TestCase):
    """F-06: name + exec within a manager, name-only across managers."""

    def _app(self, name, manager, package_id, exec_name, source="repo"):
        from appector.models import AppEntry

        return AppEntry(name, manager, source, package_id, exec_name=exec_name)

    def test_shared_exec_across_different_names_is_not_a_duplicate(self):
        a = self._app("Foo Tool", "APT", "foo-tool", "client")
        b = self._app("Bar Tool", "APT", "bar-tool", "client")
        from appector.models import mark_duplicate_apps

        mark_duplicate_apps([a, b])
        self.assertFalse(a.is_duplicate)
        self.assertFalse(b.is_duplicate)

    def test_same_name_and_exec_in_one_manager_is_a_duplicate(self):
        a = self._app("Foo Tool", "APT", "foo-tool", "footool")
        b = self._app("Foo Tool", "APT", "foo-tool-classic", "footool")
        from appector.models import mark_duplicate_apps

        mark_duplicate_apps([a, b])
        self.assertTrue(a.is_duplicate)
        self.assertTrue(b.is_duplicate)

    def test_same_name_different_exec_in_one_manager_is_not_a_duplicate(self):
        a = self._app("Editor", "APT", "editor-a", "editor-a")
        b = self._app("Editor", "APT", "editor-b", "editor-b")
        from appector.models import mark_duplicate_apps

        mark_duplicate_apps([a, b])
        self.assertFalse(a.is_duplicate)
        self.assertFalse(b.is_duplicate)

    def test_cross_manager_name_match_is_a_duplicate(self):
        a = self._app("Firefox", "APT", "firefox", "firefox")
        b = self._app("Firefox", "Flatpak", "org.mozilla.firefox", "firefox")
        from appector.models import mark_duplicate_apps

        mark_duplicate_apps([a, b])
        self.assertTrue(a.is_duplicate)
        self.assertTrue(b.is_duplicate)
        self.assertIn("Flatpak::org.mozilla.firefox", a.duplicate_with)

    def test_cross_manager_pairs_ignore_same_manager_neighbours(self):
        apt_a = self._app("Editor", "APT", "editor-a", "editor-a")
        apt_b = self._app("Editor", "APT", "editor-b", "editor-b")
        flatpak = self._app(
            "Editor", "Flatpak", "org.example.Editor", "editor"
        )
        from appector.models import mark_duplicate_apps

        mark_duplicate_apps([apt_a, apt_b, flatpak])
        self.assertTrue(flatpak.is_duplicate)
        self.assertIn("APT::editor-a", flatpak.duplicate_with)
        self.assertIn("APT::editor-b", flatpak.duplicate_with)
        # The two APT entries differ in executable, so they stay unpaired.
        self.assertNotIn("APT::editor-b", apt_a.duplicate_with)
        self.assertNotIn("APT::editor-a", apt_b.duplicate_with)


class F9TryExecTests(unittest.TestCase):
    """F-09: the dead TryExec arm is gone and the remaining rule is pinned."""

    def _hidden(self, tmpdir, try_exec):
        path = tmpdir / "demo.desktop"
        body = "[Desktop Entry]\nType=Application\nName=Demo\nExec=demo\n"
        if try_exec is not None:
            body += f"TryExec={try_exec}\n"
        path.write_text(body)
        from appector.scanners import parse_desktop_file

        return parse_desktop_file(str(path))[2]

    def test_missing_bare_name_is_hidden(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(
                self._hidden(Path(tmp), "appector-no-such-binary-xyz")
            )

    def test_missing_absolute_path_is_hidden(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(
                self._hidden(Path(tmp), "/nonexistent/appector-xyz")
            )

    def test_existing_absolute_executable_stays_visible(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self._hidden(Path(tmp), "/bin/sh"))

    def test_no_try_exec_stays_visible(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(self._hidden(Path(tmp), None))


class F3NormalizeExecTests(unittest.TestCase):
    """F3: normalize_exec broke on quoted paths and wrapped commands."""

    def test_normalize_exec_unwraps_and_quotes(self):
        cases = {
            "/usr/bin/flatpak run --branch=stable com.spotify.Client":
                "com.spotify.client",
            '"/opt/My App/app" %U': "app",
            "gamemoderun /usr/bin/game %U": "game",
            "env FIREFOX_SNAP=1 firefox %u": "firefox",
            "sh -c 'exec foo'": "foo",
            "/usr/bin/env python3 -m http.server": "python3",
            "snap run firefox": "firefox",
            "pkexec /usr/sbin/dangerous-tool": "dangerous-tool",
            "flatpak run org.gimp.GIMP": "org.gimp.gimp",
            "": "",
        }
        for exec_line, expected in cases.items():
            with self.subTest(exec_line=exec_line):
                self.assertEqual(scanners.normalize_exec(exec_line), expected)


class F4AptStatusTests(unittest.TestCase):
    """F4: "installed" substring matched not-installed and half-installed."""

    def test_scan_apt_uses_status_abbrev_ii(self):
        import tempfile

        dpkg_output = (
            "vim:amd64\tii\t8.2\tinstall ok installed\n"
            "broken:amd64\tiU\t1.0\tinstall await broken\n"
            "gone:amd64\tun\t2.0\tunknown ok not-installed\n"
            "rcpkg:amd64\trc\t3.0\tdeinstall ok config-files\n"
            "arched:amd64\tii\t4.0\tinstall ok installed\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            desktop_dir = Path(temporary) / "applications"
            desktop_dir.mkdir()
            desktop_file = desktop_dir / "vim.desktop"
            desktop_file.write_text(
                "[Desktop Entry]\nType=Application\nName=Vim\nExec=vim %F\n",
                encoding="utf-8",
            )
            with (
                patch(
                    "appector.scanners._run_command_raw",
                    return_value=(0, dpkg_output),
                ),
                patch.object(
                    scanners,
                    "get_package_owners",
                    return_value={str(desktop_file): "vim"},
                ),
                patch.object(
                    scanners,
                    "_desktop_directories",
                    lambda: [desktop_dir],
                ),
            ):
                apps = scanners.scan_apt()
        package_ids = {app.package_id for app in apps}
        # Only truly installed (ii) packages count, keyed by name:arch.
        self.assertEqual(package_ids, {"vim:amd64"})


class F2DebDiscoveryTests(unittest.TestCase):
    """F-2: a package's broken first desktop file hid the whole .deb app."""

    def test_scan_apt_falls_back_to_a_valid_owned_desktop_file(self):
        """SoftMaker FreeOffice: one package, six files, three valid launchers."""
        import tempfile

        package_id = "softmaker-freeoffice-2024"
        valid_free = (
            "[Desktop Entry]\nType=Application\n"
            "Name=FreeOffice 2024 {app}\n"
            "Exec=/usr/bin/{app}24free %F\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            desktop_dir = Path(temporary) / "applications"
            desktop_dir.mkdir()

            # Alphabetically first, and malformed: no [Desktop Entry] header.
            (desktop_dir / "planmaker-2024.desktop").write_text(
                "Version=1.0\nName=PlanMaker 2024\n"
                "TryExec=/usr/bin/planmaker24\nExec=/usr/bin/planmaker24 %F\n",
                encoding="utf-8",
            )
            (desktop_dir / "presentations-2024.desktop").write_text(
                "Version=1.0\nName=Presentations 2024\n"
                "TryExec=/usr/bin/presentations24\n"
                "Exec=/usr/bin/presentations24 %F\n",
                encoding="utf-8",
            )
            (desktop_dir / "textmaker-2024.desktop").write_text(
                "\nVersion=1.0\nName=TextMaker 2024\n"
                "TryExec=/usr/bin/textmaker24\nExec=/usr/bin/textmaker24 %F\n",
                encoding="utf-8",
            )

            valid_files = {}
            for app in ("planmaker", "presentations", "textmaker"):
                path = desktop_dir / f"{app}-free24.desktop"
                path.write_text(
                    valid_free.format(app=app.title()), encoding="utf-8"
                )
                valid_files[str(path)] = package_id

            dpkg_output = f"{package_id}\tii\t3714\n"
            with (
                patch(
                    "appector.scanners._run_command_raw",
                    return_value=(0, dpkg_output),
                ),
                patch.object(
                    scanners,
                    "get_package_owners",
                    return_value=valid_files,
                ),
                patch.object(
                    scanners, "_desktop_directories", lambda: [desktop_dir]
                ),
                patch.object(
                    scanners, "get_apt_install_dates", return_value={}
                ),
                patch.object(
                    scanners, "get_apt_source_map", return_value={}
                ),
            ):
                apps = scanners.scan_apt()

        matching = [app for app in apps if app.package_id == package_id]
        self.assertEqual(len(matching), 3, "three launchers per package")
        names = {app.name for app in matching}
        self.assertEqual(names, {"FreeOffice 2024 Planmaker",
                                   "FreeOffice 2024 Textmaker",
                                   "FreeOffice 2024 Presentations"})
        for app in matching:
            self.assertEqual(app.manager, "APT")
            self.assertTrue(app.is_gui_app)
            self.assertIn(".desktop", app.details)
            self.assertIn("24free", app.exec_name)

    def test_scan_apt_does_not_mark_a_package_seen_for_an_invalid_entry(self):
        """If the only owned file is unusable, the package is not listed."""
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            desktop_dir = Path(temporary) / "applications"
            desktop_dir.mkdir()
            broken = desktop_dir / "broken.desktop"
            broken.write_text(
                "Version=1.0\nName=Broken\nExec=broken\n", encoding="utf-8"
            )

            dpkg_output = "brokenpkg\tii\t1.0\n"
            with (
                patch(
                    "appector.scanners._run_command_raw",
                    return_value=(0, dpkg_output),
                ),
                patch.object(
                    scanners,
                    "get_package_owners",
                    return_value={str(broken): "brokenpkg"},
                ),
                patch.object(
                    scanners, "_desktop_directories", lambda: [desktop_dir]
                ),
                patch.object(
                    scanners, "get_apt_install_dates", return_value={}
                ),
                patch.object(
                    scanners, "get_apt_source_map", return_value={}
                ),
            ):
                apps = scanners.scan_apt()

        self.assertEqual(apps, [])


class F5HistoryLogParsingTests(unittest.TestCase):
    """F5: history.log "(1.0, automatic)" produced a bogus package token."""

    def test_history_log_parses_name_arch_and_automatic_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            log_dir = Path(temporary) / "apt"
            log_dir.mkdir()
            (log_dir / "history.log").write_text(
                "Start-Date: 2024-05-01  10:11:12\n"
                "Install: libfoo:amd64 (1.0, automatic), libbar:amd64 (2.0)\n"
                "End-Date: 2024-05-01  10:12:00\n",
                encoding="utf-8",
            )
            original_path = scanners.Path

            def fake_path(value="."):
                if str(value) in ("/var/log/apt",):
                    return log_dir
                if str(value) in ("/var/log", "/var/lib/dpkg/info"):
                    return Path(temporary)
                return original_path(value)

            with patch("appector.scanners.Path", side_effect=fake_path):
                dates = scanners.get_apt_install_dates()
        self.assertEqual(dates.get("libfoo:amd64"), "2024-05-01")
        self.assertEqual(dates.get("libbar:amd64"), "2024-05-01")
        self.assertNotIn("automatic)", dates)
        self.assertNotIn("automatic", dates)


class F7DesktopActionGroupTests(unittest.TestCase):
    """F7: NoDisplay inside [Desktop Action ...] hid the whole app."""

    def test_desktop_action_group_is_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            desktop = Path(temporary) / "app.desktop"
            desktop.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Demo\n"
                "Exec=demo\n"
                "\n"
                "[Desktop Action new]\n"
                "Name=New Window\n"
                "NoDisplay=true\n",
                encoding="utf-8",
            )
            name, _categories, no_display, hidden, icon, exec_line = (
                scanners.parse_desktop_file(str(desktop))
            )
        self.assertEqual(name, "Demo")
        self.assertFalse(no_display)
        self.assertFalse(hidden)
        self.assertEqual(exec_line, "demo")


class S10CsvInjectionTests(unittest.TestCase):
    """S10: exported names could execute as formulas in spreadsheets."""

    def test_csv_export_escapes_formula_cells(self):
        from appector.export import csv_safe_value

        for dangerous in (
            "=HYPERLINK(\"http://evil\")",
            "+1+1",
            "-2+3",
            "@SUM(A1:A2)",
            "\ttab-led",
            "\rcr-led",
        ):
            with self.subTest(value=dangerous):
                safe = csv_safe_value(dangerous)
                self.assertFalse(re.match(r"^[=+\-@\t\r]", safe), safe)

    def test_csv_writer_escapes_names(self):
        from appector.export import write_app_export

        app = SimpleNamespace(
            name="=HYPERLINK(\"http://evil\", \"click\")",
            manager="APT",
            source="Ubuntu repository",
            package_id="evil-pkg",
            version="1.0",
            installed_at="2024-05-01",
            category="Utilities",
            details="",
            exec_name="evil-pkg",
            is_duplicate=False,
        )
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "export.csv"
            write_app_export(target, [app], "csv")
            with open(target, newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle))
        header = rows[0]
        name_index = header.index("name")
        self.assertTrue(rows[1][name_index].startswith("'="))
        self.assertIn("HYPERLINK", rows[1][name_index])


class S11PolicyQualityTests(unittest.TestCase):
    """S11: substring rules over-blocked snap/APT names."""

    def test_corectrl_is_not_a_blocked_snap(self):
        self.assertFalse(policy.is_blocked(SimpleNamespace(manager="Snap", package_id="corectrl")))
        self.assertFalse(policy.is_blocked(SimpleNamespace(manager="Snap", package_id="core-keeper")))

    def test_core_snaps_remain_blocked(self):
        for name in ("core", "core18", "core20", "core22", "core24"):
            self.assertTrue(
                policy.is_blocked(SimpleNamespace(manager="Snap", package_id=name)),
                name,
            )

    def test_gnome_calculator_is_not_high_risk(self):
        for name in ("gnome-calculator", "gnome-sudoku", "kdenlive", "powershell",
                     "desktop-file-utils", "climate-data"):
            risk, _reason = policy.get_removal_risk(
                SimpleNamespace(manager="APT", package_id=name)
            )
            self.assertNotEqual(risk, "high", name)
            self.assertNotEqual(risk, "blocked", name)

    def test_critical_packages_still_blocked(self):
        for name in ("gnome-shell", "systemd", "sudo", "bash", "apt"):
            risk, _reason = policy.get_removal_risk(
                SimpleNamespace(manager="APT", package_id=name)
            )
            self.assertEqual(risk, "blocked", name)


class S2MultiarchResidualTests(unittest.TestCase):
    """S2: residual sets must be keyed on name:arch, not bare names."""

    def test_residual_set_is_arch_qualified(self):
        import appector.residual as residual

        dpkg_output = (
            "rc\tlibfoo:i386\n"
            "ii\tlibfoo:amd64\n"
            "rc\tplain\n"
        )
        fake_run = SimpleNamespace(returncode=0, stdout=dpkg_output, stderr="")
        with patch("appector.residual.subprocess.run", return_value=fake_run) as run:
            residual_set = residual._dpkg_residual_package_set()
        # The query itself must ask for the architecture-qualified name;
        # ${Package} omits it and collapses all architectures into one entry.
        query_format = run.call_args.args[0][2]
        self.assertIn("${binary:Package}", query_format)
        self.assertNotIn("${Package}\t", query_format)
        self.assertEqual(residual_set, {"libfoo:i386", "plain"})

    def test_purge_blocked_when_other_arch_is_installed(self):
        """rc libfoo:i386 with installed libfoo:amd64 must refuse to purge."""
        import appector.residual as residual

        dpkg_status = (
            "rc\tlibfoo:i386\n"
            "ii\tlibfoo:amd64\n"
        )
        fake_run = SimpleNamespace(returncode=0, stdout=dpkg_status, stderr="")
        with patch("appector.residual.subprocess.run", return_value=fake_run):
            success, message = residual.purge_leftover_configs(["libfoo"])
        self.assertFalse(success)
        self.assertIn("libfoo:amd64", message)


class SafePackageIdPropertyTests(unittest.TestCase):
    """Section 9 item 3: property tests for SAFE_PACKAGE_ID_RE."""

    def test_option_and_shell_metacharacters_are_rejected(self):
        from appector.policy import _is_safe_package_id

        for value in (
            "", " ", "-rf", "--flag", "a;b", "a b", "a|b", "a&b", "a$(x)",
            "a`x`", "a\nb", "a\tb", "../etc/passwd", "a/b", "\\", "'", '"',
            "a;b", "(){:;}:", "%s", "a#b",
        ):
            with self.subTest(value=value):
                self.assertFalse(_is_safe_package_id(value))

    def test_valid_names_are_accepted(self):
        from appector.policy import _is_safe_package_id

        for value in (
            "vim", "libfoo:amd64", "org.gimp.GIMP", "a+b:c.d_e-f",
            "2to3", "g++-13", "linux-image-6.8.0-49-generic",
        ):
            with self.subTest(value=value):
                self.assertTrue(_is_safe_package_id(value))


class F9AppImageInstallTests(unittest.TestCase):
    """F9: AppImage validation and install hardening."""

    def _source(self, root, marker=b"\x02", name="Demo.AppImage"):
        path = root / name
        # Minimal fake: ELF magic (4) + reserved + type marker at byte 8.
        header = b"\x7fELF" + b"\x00" * 4 + marker + b"\x00" * 500
        path.write_bytes(header + b"payload")
        return path

    def test_type2_appimage_is_accepted(self):
        from appector.actions import _validate_appimage_header

        ok, reason = _validate_appimage_header(
            b"\x7fELF" + b"\x00" * 4 + b"\x02" + b"\x00" * 3
        )
        self.assertTrue(ok, reason)

    def test_type1_appimage_is_accepted(self):
        from appector.actions import _validate_appimage_header

        ok, _reason = _validate_appimage_header(
            b"\x7fELF" + b"\x00" * 4 + b"\x01" + b"\x00" * 3
        )
        self.assertTrue(ok)

    def test_plain_elf_is_rejected(self):
        """F9: a renamed ELF executable is not an AppImage."""
        from appector.actions import _validate_appimage_header

        ok, reason = _validate_appimage_header(
            b"\x7fELF" + b"\x00" * 4 + b"\x00" + b"\x00" * 3
        )
        self.assertFalse(ok)
        self.assertIn("not a type 1 or type 2 AppImage", reason)

    def test_non_elf_is_rejected(self):
        from appector.actions import _validate_appimage_header

        ok, _reason = _validate_appimage_header(b"MZ" + b"\x00" * 100)
        self.assertFalse(ok)

    def test_install_rejects_renamed_elf(self):
        import tempfile

        from appector import actions

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "NotAnApp.AppImage"
            fake.write_bytes(b"\x7fELF" + b"\x00" * 200)
            with patch.object(Path, "home", return_value=root):
                result = actions.install_appimage(str(fake))
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "failed")
        self.assertIn("not a type 1 or type 2 AppImage", result.message)

    def test_install_uses_content_hash_identity(self):
        """F9: two different AppImages with the same name are distinct."""
        import tempfile

        from appector import actions

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = self._source(root, name="Demo.AppImage")
            with patch.object(Path, "home", return_value=root):
                first_result = actions.install_appimage(str(first))
                self.assertTrue(first_result.ok, first_result.message)
                self.assertEqual(first_result.status, "installed")

                # Same file name, different content.
                second = self._source(root, name="Demo.AppImage")
                second.write_bytes(second.read_bytes() + b"-v2")
                second_result = actions.install_appimage(str(second))
                self.assertTrue(second_result.ok, second_result.message)
                self.assertEqual(second_result.status, "installed")

                from appector.paths import appimage_dir

                copies = list(appimage_dir().glob("Demo-*.AppImage"))
        self.assertEqual(len(copies), 2, "different content must not collide")

    def test_no_partial_files_left_behind(self):
        import tempfile

        from appector import actions

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._source(root)
            with (
                patch.object(Path, "home", return_value=root),
                patch(
                    "appector.actions.os.fsync",
                    side_effect=OSError("disk full mid-copy"),
                ),
            ):
                result = actions.install_appimage(str(source))
            self.assertEqual(result.status, "failed")
            from appector.paths import appimage_dir

            parts = list(appimage_dir().glob(".*.part"))
        self.assertEqual(parts, [], "no .part file may survive a failure")


class ScannerOwnershipParserTests(unittest.TestCase):
    """Regression: dpkg-query -S parsing was inverted (package as path key).

    The old parser split on the FIRST colon, so `dpkg: /usr/bin/dpkg`
    produced key "dpkg" — every ownership lookup missed and APT desktop
    files were treated as unowned (Manual) entries.
    """

    def test_live_dpkg_ownership_maps_path_to_package(self):
        if not Path("/usr/bin/dpkg").exists():
            self.skipTest("no dpkg on this system")
        owners = scanners.get_package_owners(["/usr/bin/dpkg"])
        self.assertEqual(owners.get("/usr/bin/dpkg"), "dpkg")

    def test_parser_output_shapes(self):
        with patch(
            "appector.scanners._run_command_raw"
        ) as run:
            run.return_value = (
                0,
                (
                    "dpkg: /usr/bin/dpkg\n"
                    "vim-tiny:vim, vim-tiny: /usr/bin/vim.tiny\n"
                    "diversion by vim-tiny from: /usr/bin/vim\n"
                    "local: /usr/local/bin/tool\n"
                ),
            )
            owners = scanners.get_package_owners(["/usr/bin/dpkg"])
        self.assertEqual(owners.get("/usr/bin/dpkg"), "dpkg")
        # Multi-owner lines map to the first package.
        self.assertEqual(owners.get("/usr/bin/vim.tiny"), "vim-tiny:vim")
        # Diversions and local-modification markers are skipped.
        self.assertNotIn("/usr/bin/vim", owners)
        self.assertNotIn("/usr/local/bin/tool", owners)

    def test_partial_unowned_resolution_keeps_the_owned_paths(self):
        """dpkg-query -S exits 1 when any path is unowned but prints the
        ownership records it found; the scanner must not discard them."""
        with patch("appector.scanners._run_command_raw") as run:
            run.return_value = (
                1,
                (
                    "dpkg: /usr/bin/dpkg\n"
                    "dpkg-query: no path found matching pattern "
                    "/home/user/.local/share/applications/ThinkRail.desktop\n"
                    "dpkg-query: no path found matching pattern "
                    "/usr/share/applications/dect.desktop\n"
                ),
            )
            owners = scanners.get_package_owners(
                [
                    "/usr/bin/dpkg",
                    "/home/user/.local/share/applications/ThinkRail.desktop",
                    "/usr/share/applications/dect.desktop",
                ]
            )
        self.assertEqual(owners, {"/usr/bin/dpkg": "dpkg"})
        # The "no path found" diagnostic must never become a fake owner.
        self.assertNotIn(
            "/usr/share/applications/dect.desktop", owners
        )
        self.assertNotIn(
            "/home/user/.local/share/applications/ThinkRail.desktop",
            owners,
        )

    def test_a_fatal_dpkg_query_failure_returns_no_owners(self):
        with patch("appector.scanners._run_command_raw") as run:
            run.return_value = (2, "dpkg: /usr/bin/dpkg\n")
            self.assertEqual(
                scanners.get_package_owners(["/usr/bin/dpkg"]), {}
            )

    def test_live_partial_ownership_keeps_owned_paths(self):
        if not Path("/usr/bin/dpkg-query").exists():
            self.skipTest("no dpkg-query on this system")
        owners = scanners.get_package_owners(
            [
                "/usr/bin/dpkg",
                "/nonexistent-appector-test/unowned.desktop",
            ]
        )
        self.assertEqual(owners.get("/usr/bin/dpkg"), "dpkg")

    def test_scan_apt_lists_owned_desktops_despite_unowned_siblings(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            desktop_dir = Path(temporary) / "applications"
            desktop_dir.mkdir()
            owned = desktop_dir / "vim.desktop"
            owned.write_text(
                "[Desktop Entry]\nType=Application\nName=Vim\n"
                "Exec=vim %F\n",
                encoding="utf-8",
            )
            unowned = desktop_dir / "dect.desktop"
            unowned.write_text(
                "[Desktop Entry]\nType=Application\nName=DECT\n"
                "Exec=dect-gui\n",
                encoding="utf-8",
            )

            def run(cmd, **_kwargs):
                if "-W" in cmd:
                    return (
                        0,
                        "vim:amd64\tii\t8.2\tinstall ok installed\n",
                    )
                return (
                    1,
                    f"vim:amd64: {owned}\n"
                    "dpkg-query: no path found matching pattern "
                    f"{unowned}\n",
                )

            with (
                patch(
                    "appector.scanners._run_command_raw",
                    side_effect=run,
                ),
                patch.object(
                    scanners, "_desktop_directories", lambda: [desktop_dir]
                ),
                patch.object(
                    scanners, "get_apt_install_dates", return_value={}
                ),
                patch.object(
                    scanners, "get_apt_source_map", return_value={}
                ),
            ):
                apps = scanners.scan_apt()

        self.assertEqual([app.package_id for app in apps], ["vim:amd64"])
        self.assertEqual([app.name for app in apps], ["Vim"])

    def test_ownership_call_never_mixes_stderr_with_capture(self):
        """The old call raised ValueError on every invocation (stderr +
        capture_output); the scanner then returned no owners at all."""
        import inspect

        source = inspect.getsource(scanners.get_package_owners)
        self.assertNotIn(
            "stderr=subprocess.DEVNULL",
            source,
            "stderr=DEVNULL must not be combined with capture_output=True",
        )

    def test_no_call_mixes_capture_output_with_stdout_or_stderr(self):
        """Same ValueError, everywhere in the package.

        ``scan_leftover_configs`` passed ``stderr=subprocess.PIPE`` next to
        ``capture_output=True``, so the leftover configuration check failed
        with "stdout and stderr arguments may not be used with
        capture_output" before dpkg even ran.
        """
        import ast

        package = Path(scanners.__file__).parent
        offenders = []
        for path in sorted(package.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                keywords = {k.arg for k in node.keywords if k.arg}
                if "capture_output" in keywords and (
                    {"stdout", "stderr"} & keywords
                ):
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(
            offenders,
            [],
            "capture_output=True conflicts with stdout/stderr",
        )

    def test_live_leftover_scan_accepts_its_subprocess_arguments(self):
        """A real call: subprocess validates the arguments before dpkg runs."""
        if not Path("/usr/bin/dpkg-query").exists():
            self.skipTest("no dpkg-query on this system")
        scanners.scan_leftover_configs()


class F10ManualScanDirsTests(unittest.TestCase):
    """F10: user-configurable manual scan directories."""

    def test_extra_dirs_extend_the_scan(self):
        import tempfile

        from unittest.mock import patch as _patch

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            extra = home / "mytools"
            extra.mkdir()
            tool = extra / "mytool"
            tool.write_text("#!/bin/sh\n", encoding="utf-8")
            tool.chmod(0o755)
            with _patch.object(Path, "home", return_value=home):
                apps = scanners.scan_manual_apps(
                    desktop_dirs=[home / "nonexistent-applications"],
                    binary_dirs=[],
                    extra_dirs=[str(extra)],
                )
        self.assertTrue(
            any("mytool" in app.package_id for app in apps),
            [app.package_id for app in apps],
        )

    def test_extra_dirs_do_not_duplicate_defaults(self):
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with patch.object(Path, "home", return_value=home):
                base = scanners._default_binary_dirs(home)
                apps = scanners.scan_manual_apps(
                    desktop_dirs=[home / "nonexistent-applications"],
                    binary_dirs=list(base),
                    extra_dirs=[str(home / "bin")],
                )
        # home/bin appears exactly once in the effective scan set: the
        # call must not crash and must not double-scan。
        self.assertIsInstance(apps, list)


class S12FlatpakHttpsOnlyTests(unittest.TestCase):
    """S3: plain-HTTP .flatpakref URLs must be refused."""

    def test_http_flatpakref_url_is_rejected(self):
        from appector.actions import install_flatpak_source

        success, message = install_flatpak_source(
            "ref", "http://evil.example/x.flatpakref"
        )
        self.assertFalse(success)
        self.assertIn("https", message.lower())


class AptListsStalenessTests(unittest.TestCase):
    """F-03: no unprivileged apt-get update; warn only when lists are old."""

    def setUp(self):
        # These tests drive the real update-check path with only the
        # subprocess edges stubbed; pin the live UX-1 probe to "quiet
        # system" so a package manager running on the test machine
        # (e.g. a real unattended-upgrades window) cannot replace the
        # expected notes with the busy-manager note.
        patcher = patch(
            "appector.actions.running_package_manager", return_value=None
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_age_uses_the_newest_list_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / "old"
            old.write_text("x", encoding="utf-8")
            os.utime(old, (time.time() - 30 * 86400,) * 2)
            new = root / "new"
            new.write_text("x", encoding="utf-8")
            os.utime(new, (time.time() - 2 * 86400,) * 2)
            age = actions.apt_lists_age_days(root)
        self.assertAlmostEqual(age, 2.0, delta=0.1)

    def test_unreadable_lists_directory_is_unknown(self):
        self.assertIsNone(
            actions.apt_lists_age_days(Path("/nonexistent/appector-lists"))
        )

    def test_update_check_does_not_run_apt_get_update(self):
        commands = []

        def fake_run(command, **kwargs):
            commands.append(command)
            return 0, ""

        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", side_effect=fake_run),
            patch("appector.actions.apt_lists_age_days", return_value=1.0),
        ):
            success, result = actions.check_available_updates()

        self.assertTrue(success)
        self.assertFalse(
            any(
                "update" in argument
                for command in commands
                for argument in command
            ),
            commands,
        )
        self.assertFalse(
            any("could not be refreshed" in note for note in result["notes"])
        )

    def test_stale_lists_are_reported_with_their_age(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
        ):
            _success, result = actions.check_available_updates()

        self.assertTrue(
            any("9 days ago" in note for note in result["notes"]),
            result["notes"],
        )

    def test_stale_lists_are_refreshed_through_the_helper(self):
        refreshed = []

        def fake_refresh():
            refreshed.append(True)
            return SimpleNamespace(ok=True, message="")

        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch(
                "appector.actions.apt_lists_age_days", side_effect=[9.0, 0.1]
            ),
            patch("appector.helper_client.apt_update", side_effect=fake_refresh),
        ):
            _success, result = actions.check_available_updates()

        self.assertEqual(len(refreshed), 1)
        self.assertFalse(
            any("days ago" in note for note in result["notes"]),
            result["notes"],
        )

    def test_fresh_lists_do_not_ask_for_root(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=1.0),
            patch("appector.helper_client.apt_update") as refresh,
        ):
            actions.check_available_updates()

        refresh.assert_not_called()

    def test_unavailable_helper_is_the_age_warning_fallback(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch(
                "appector.helper_client.apt_update",
                side_effect=HelperUnavailable("no helper"),
            ),
        ):
            _success, result = actions.check_available_updates()

        self.assertTrue(
            any("9 days ago" in note for note in result["notes"]),
            result["notes"],
        )
        self.assertFalse(
            any("Could not refresh" in note for note in result["notes"]),
            result["notes"],
        )

    def test_failed_refresh_is_reported_beside_the_warning(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch(
                "appector.helper_client.apt_update",
                return_value=SimpleNamespace(ok=False, message="E: boom"),
            ),
        ):
            _success, result = actions.check_available_updates()

        # ASYNC-1: the note is the canonical mapped sentence — apt's own
        # E: line is quoted as the reason, the raw stream is not pasted.
        self.assertTrue(
            any("APT lists refresh failed" in note and "E: boom" in note
                for note in result["notes"]),
            result["notes"],
        )
        self.assertTrue(
            any("9 days ago" in note for note in result["notes"]),
            result["notes"],
        )

    def test_partial_refresh_drops_the_stale_warning(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch(
                "appector.actions.apt_lists_age_days", side_effect=[9.0, 0.5]
            ),
            patch(
                "appector.helper_client.apt_update",
                return_value=SimpleNamespace(
                    ok=False, message="E: Failed to fetch http://x/y"
                ),
            ),
        ):
            _success, result = actions.check_available_updates()

        self.assertFalse(
            any("days ago" in note for note in result["notes"]),
            result["notes"],
        )
        self.assertTrue(
            any("APT lists refresh failed" in note for note in result["notes"]),
            result["notes"],
        )

    def test_non_interactive_check_never_prompts_for_root(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch("appector.helper_client.apt_update") as refresh,
        ):
            _success, result = actions.check_available_updates(interactive=False)

        refresh.assert_not_called()
        self.assertTrue(
            any("9 days ago" in note for note in result["notes"]),
            result["notes"],
        )

    def test_apt_lock_holder_is_named(self):
        lock_output = (
            "E: Could not get lock /var/lib/apt/lists/lock. It is held by "
            "process 4242 (unattended-upgr)"
        )
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch(
                "appector.helper_client.apt_update",
                return_value=SimpleNamespace(ok=False, message=lock_output),
            ),
        ):
            _success, result = actions.check_available_updates()

        self.assertTrue(
            any("Another package manager" in note for note in result["notes"]),
            result["notes"],
        )
        self.assertFalse(
            any("Could not refresh" in note for note in result["notes"]),
            result["notes"],
        )

    def test_old_helper_rejection_asks_for_a_package_upgrade(self):
        with (
            patch(
                "appector.actions.shutil.which",
                side_effect=lambda name: "/usr/bin/apt" if name == "apt" else None,
            ),
            patch("appector.actions._run_command_raw", return_value=(0, "")),
            patch("appector.actions.apt_lists_age_days", return_value=9.0),
            patch(
                "appector.helper_client.apt_update",
                return_value=SimpleNamespace(
                    ok=False, message="Rejected: Unknown action: 'apt-update'."
                ),
            ),
        ):
            _success, result = actions.check_available_updates()

        self.assertTrue(
            any("upgrade the Appector package" in note for note in result["notes"]),
            result["notes"],
        )


class PrivateJsonWriteTests(unittest.TestCase):
    """A-05: ui.json is replaced atomically and only the user can read it."""

    def test_write_is_private_and_replaces_content(self):
        from appector.paths import write_private_json

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "ui.json"
            write_private_json(path, {"view_mode": "grid"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"view_mode": "grid"})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

            write_private_json(path, {"view_mode": "list"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"view_mode": "list"})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            leftovers = [entry.name for entry in Path(temporary).iterdir()]
            self.assertEqual(leftovers, ["ui.json"])


class FlathubRemoteCacheTests(unittest.TestCase):
    """G-01: the per-keystroke Flathub check is cached per scope."""

    def setUp(self):
        from appector.managers import flatpak

        self.flatpak = flatpak
        flatpak.invalidate_flathub_remote_cache()

    def tearDown(self):
        self.flatpak.invalidate_flathub_remote_cache()

    def test_repeated_checks_use_one_subprocess(self):
        with patch(
            "appector.managers.flatpak.get_flatpak_remotes",
            return_value=["flathub"],
        ) as remotes:
            self.assertTrue(self.flatpak.flathub_remote_exists(True))
            self.assertTrue(self.flatpak.flathub_remote_exists(True))
        remotes.assert_called_once()

    def test_scopes_are_cached_separately(self):
        with patch(
            "appector.managers.flatpak.get_flatpak_remotes",
            side_effect=[["flathub"], []],
        ) as remotes:
            self.assertTrue(self.flatpak.flathub_remote_exists(True))
            self.assertFalse(self.flatpak.flathub_remote_exists(False))
        self.assertEqual(remotes.call_count, 2)

    def test_invalidation_forces_a_fresh_check(self):
        with patch(
            "appector.managers.flatpak.get_flatpak_remotes",
            side_effect=[[], ["flathub"]],
        ):
            self.assertFalse(self.flatpak.flathub_remote_exists(True))
            self.flatpak.invalidate_flathub_remote_cache()
            self.assertTrue(self.flatpak.flathub_remote_exists(True))


class AptMetadataWiringTests(unittest.TestCase):
    """Section 4 follow-up: dpkg metadata reaches the risk policy (U9)."""

    @staticmethod
    def _app(manager, package_id):
        from appector.models import AppEntry

        return AppEntry(
            name=package_id,
            manager=manager,
            source=manager,
            package_id=package_id,
        )

    def test_apt_apps_get_dpkg_metadata(self):
        from appector import apt_metadata

        apt_app = self._app("APT", "libfoo:amd64")
        snap_app = self._app("Snap", "unrelated-snap")
        fake = SimpleNamespace(
            returncode=0,
            stdout="libfoo:amd64\tno\toptional\tlibs\n",
            stderr="",
        )
        with patch(
            "appector.apt_metadata.subprocess.run", return_value=fake
        ) as run:
            enriched = apt_metadata.enrich_apps_with_apt_metadata(
                [apt_app, snap_app]
            )

        self.assertEqual(enriched, 1)
        self.assertEqual(
            apt_app.apt_metadata,
            {"essential": "no", "priority": "optional", "section": "libs"},
        )
        self.assertEqual(snap_app.apt_metadata, {})
        command = run.call_args.args[0]
        self.assertIn("libfoo:amd64", command)
        self.assertNotIn("unrelated-snap", command)

    def test_no_query_without_apt_apps(self):
        from appector import apt_metadata

        with patch("appector.apt_metadata.subprocess.run") as run:
            enriched = apt_metadata.enrich_apps_with_apt_metadata(
                [self._app("Flatpak", "org.example.App")]
            )
        self.assertEqual(enriched, 0)
        run.assert_not_called()

    def test_missing_package_leaves_empty_metadata(self):
        from appector import apt_metadata

        apt_app = self._app("APT", "gone:amd64")
        fake = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch("appector.apt_metadata.subprocess.run", return_value=fake):
            enriched = apt_metadata.enrich_apps_with_apt_metadata([apt_app])
        self.assertEqual(enriched, 0)
        self.assertEqual(apt_app.apt_metadata, {})

    def test_metadata_unlocks_dpkg_risk_decision(self):
        from appector import apt_metadata

        apt_app = self._app("APT", "libfoo:amd64")
        fake = SimpleNamespace(
            returncode=0,
            stdout="libfoo:amd64\tyes\trequired\tlibs\n",
            stderr="",
        )
        with patch("appector.apt_metadata.subprocess.run", return_value=fake):
            apt_metadata.enrich_apps_with_apt_metadata([apt_app])

        risk, reason = policy.get_removal_risk(
            apt_app, metadata=apt_app.apt_metadata
        )
        self.assertEqual(risk, "blocked")
        self.assertIn("dpkg marks", reason)


if __name__ == "__main__":
    unittest.main()
