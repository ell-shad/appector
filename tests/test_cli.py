"""Headless read-only commands (§14 N-5).

Pins the CLI contract: verb dispatch without GTK, JSON on stdout and
diagnostics on stderr, exit codes 0/1/2/100, root refusal, and a
subprocess proof that the whole import chain stays free of ``gi`` —
the commands must run on a machine without libadwaita.
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from appector import cli, main as main_module
from appector.app_leftovers import Leftover
from appector.models import AppEntry
from appector.scanners import ScanResult


class CliDispatchTests(unittest.TestCase):
    """A leading verb reaches the CLI; everything else stays the GUI."""

    def test_every_verb_dispatches_to_the_headless_commands(self):
        for verb in ("list", "updates", "leftovers", "install"):
            with self.subTest(verb=verb), patch.object(
                cli, "run", return_value=7
            ) as run:
                code = main_module.main([verb, "--json"])
            self.assertEqual(code, 7)
            run.assert_called_once_with([verb, "--json"])

    def test_a_gui_invocation_never_reaches_the_cli(self):
        application = Mock()
        with (
            patch.object(cli, "run") as run,
            patch.dict(
                sys.modules, {"appector.app": Mock(AppectorApp=application)}
            ),
        ):
            main_module.main(["something.deb"])
        run.assert_not_called()
        application.assert_called_once()

    def test_unknown_flags_still_belong_to_the_gui_parser(self):
        with (
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(SystemExit) as exit_info,
        ):
            main_module.main(["--definitely-not-a-flag"])
        self.assertEqual(exit_info.exception.code, 2)

    def test_the_gui_help_points_at_the_headless_commands(self):
        with (
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            self.assertRaises(SystemExit) as exit_info,
        ):
            main_module.main(["--help"])
        self.assertEqual(exit_info.exception.code, 0)
        self.assertIn("appector list", stdout.getvalue())
        self.assertIn("appector install", stdout.getvalue())

    def test_each_verb_has_its_own_help(self):
        with (
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            self.assertRaises(SystemExit) as exit_info,
        ):
            cli.run(["leftovers", "--help"])
        self.assertEqual(exit_info.exception.code, 0)
        self.assertIn("--min-age-hours", stdout.getvalue())

    def test_an_unknown_verb_is_a_usage_error(self):
        with (
            patch("sys.stderr", new_callable=io.StringIO),
            self.assertRaises(SystemExit) as exit_info,
        ):
            cli.run(["frobnicate"])
        self.assertEqual(exit_info.exception.code, 2)


class CliRootRefusalTests(unittest.TestCase):
    def test_the_cli_refuses_to_run_as_root(self):
        stderr = io.StringIO()
        with (
            patch("appector.cli.os.geteuid", return_value=0),
            patch("appector.scanners.scan_all") as scan_all,
            patch("sys.stderr", stderr),
        ):
            self.assertEqual(cli.run(["list"]), 1)
        scan_all.assert_not_called()
        self.assertIn("must not be run as root", stderr.getvalue())


class ListCommandTests(unittest.TestCase):
    @staticmethod
    def _result():
        return ScanResult(
            apps=[
                AppEntry(
                    name="Firefox",
                    manager="APT",
                    source="local",
                    package_id="firefox",
                    version="1.0",
                ),
                AppEntry(
                    name="Editor",
                    manager="Flatpak",
                    source="remote",
                    package_id="org.example.Editor",
                ),
            ],
            source_status=[
                ("APT", "ok", "2 item(s)"),
                ("Snap", "failed", "boom"),
            ],
        )

    def test_json_is_typed_and_carries_the_source_status(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("appector.scanners.scan_all", return_value=self._result()),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["list", "--json"])

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["command"], "list")
        self.assertEqual(
            [row["package_id"] for row in payload["apps"]],
            ["firefox", "org.example.Editor"],
        )
        # Real JSON types, not the export's "yes"/"" stringification.
        self.assertIs(payload["apps"][0]["is_gui_app"], True)
        self.assertEqual(payload["sources"][1]["status"], "failed")
        # JSON mode keeps stderr silent: jq must never see a warning.
        self.assertEqual(stderr.getvalue(), "")

    def test_human_output_separates_warnings_from_rows(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("appector.scanners.scan_all", return_value=self._result()),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["list"])

        self.assertEqual(code, 0)
        self.assertIn("firefox", stdout.getvalue())
        self.assertNotIn("warning", stdout.getvalue())
        self.assertIn("warning: Snap scan failed: boom", stderr.getvalue())
        self.assertIn("2 application(s).", stderr.getvalue())

    def test_a_scan_failure_is_a_logged_line_not_a_traceback(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch(
                "appector.scanners.scan_all",
                side_effect=OSError("no dpkg here"),
            ),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["list"])

        self.assertEqual(code, 1)
        self.assertIn("appector list: no dpkg here", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class UpdatesCommandTests(unittest.TestCase):
    @staticmethod
    def _report(*, updates=None, errors=None):
        return {
            "updates": updates or [],
            "checks": [("APT", 1)] if not errors else [],
            "errors": errors or [],
            "notes": ["stale lists"],
            "sources": [{"source": "APT", "count": 1, "status": "ok"}],
        }

    def test_updates_available_exit_100_and_never_asks_polkit(self):
        report = self._report(
            updates=[
                {
                    "manager": "APT",
                    "scope": None,
                    "id": "firefox",
                    "detail": "1.0 [upgradable from: 0.9]",
                }
            ]
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch(
                "appector.actions.check_available_updates",
                return_value=(True, report),
            ) as check,
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["updates"])

        self.assertEqual(code, cli.EXIT_UPDATES_AVAILABLE)
        # The background-check mode: no polkit prompt, ever.
        check.assert_called_once_with(interactive=False)
        self.assertIn("APT firefox", stdout.getvalue())
        self.assertIn("note: stale lists", stderr.getvalue())

    def test_a_confident_all_clear_exits_zero(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch(
                "appector.actions.check_available_updates",
                return_value=(True, self._report()),
            ),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["updates"])

        self.assertEqual(code, 0)
        self.assertIn("No updates found.", stderr.getvalue())

    def test_an_incomplete_check_never_looks_like_an_all_clear(self):
        for success, report in (
            (True, self._report(errors=["APT update check failed"])),
            (False, self._report()),
        ):
            with self.subTest(success=success), patch(
                "appector.actions.check_available_updates",
                return_value=(success, report),
            ), patch("sys.stdout", io.StringIO()), patch(
                "sys.stderr", io.StringIO()
            ):
                self.assertEqual(cli.run(["updates"]), 1)

    def test_json_carries_the_whole_report(self):
        report = self._report(
            updates=[{"manager": "Snap", "scope": None, "id": "foo", "detail": ""}]
        )
        stdout = io.StringIO()
        with (
            patch(
                "appector.actions.check_available_updates",
                return_value=(True, report),
            ),
            patch("sys.stdout", stdout),
            patch("sys.stderr", io.StringIO()),
        ):
            code = cli.run(["updates", "--json"])

        self.assertEqual(code, 100)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["command"], "updates")
        self.assertIs(payload["success"], True)
        self.assertEqual(payload["updates"], report["updates"])
        self.assertEqual(payload["sources"], report["sources"])


class LeftoversCommandTests(unittest.TestCase):
    @staticmethod
    def _values(**overrides):
        """The real shape of ``settings.current()`` for these two keys."""
        values = {"cleanup_keep_paths": [], "cleanup_min_age_hours": 0}
        values.update(overrides)
        return values

    @staticmethod
    def _leftovers():
        return [
            Leftover(
                path="/home/user/.config/gone",
                kind="config",
                name="gone",
                files=3,
                bytes=2048,
            )
        ]

    def test_defaults_come_from_the_cleanup_settings(self):
        values = {"cleanup_keep_paths": ["/keep/me"], "cleanup_min_age_hours": 6}
        stdout = io.StringIO()
        with (
            patch("appector.settings.current", return_value=values),
            patch(
                "appector.app_leftovers.find_leftovers",
                return_value=(self._leftovers(), ["over the cap"]),
            ) as find,
            patch("sys.stdout", stdout),
            patch("sys.stderr", io.StringIO()),
        ):
            code = cli.run(["leftovers", "--json"])

        self.assertEqual(code, 0)
        find.assert_called_once_with(keep=["/keep/me"], min_age_hours=6)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["command"], "leftovers")
        self.assertEqual(payload["leftovers"][0]["bytes"], 2048)
        # Warnings (safety caps, uncheckable roots) are part of the
        # contract, not noise to drop on the floor.
        self.assertEqual(payload["warnings"], ["over the cap"])

    def test_flags_override_the_settings(self):
        with (
            patch("appector.settings.current", return_value=self._values()),
            patch(
                "appector.app_leftovers.find_leftovers",
                return_value=([], []),
            ) as find,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            code = cli.run(
                ["leftovers", "--keep", "/a", "--keep", "/b",
                 "--min-age-hours", "24"]
            )

        self.assertEqual(code, 0)
        find.assert_called_once_with(keep=["/a", "/b"], min_age_hours=24)

    def test_human_output_measures_each_folder(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("appector.settings.current", return_value=self._values()),
            patch(
                "appector.app_leftovers.find_leftovers",
                return_value=(self._leftovers(), ["cap warning"]),
            ),
            patch("sys.stdout", stdout),
            patch("sys.stderr", stderr),
        ):
            code = cli.run(["leftovers"])

        self.assertEqual(code, 0)
        self.assertIn("/home/user/.config/gone", stdout.getvalue())
        self.assertIn("3 file(s), 2.0 KB", stdout.getvalue())
        # Warnings stay on stderr so stdout remains a clean row stream.
        self.assertIn("warning: cap warning", stderr.getvalue())
        self.assertIn("1 leftover(s).", stderr.getvalue())

    def test_an_empty_result_is_success(self):
        with (
            patch("appector.settings.current", return_value=self._values()),
            patch("appector.app_leftovers.find_leftovers", return_value=([], [])),
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            self.assertEqual(cli.run(["leftovers", "--json"]), 0)


class InstallCommandTests(unittest.TestCase):
    """``appector install``: preview by default, consent is ``--yes``.

    The verb reuses the GUI's managers, so the tests pin the contract
    around them: the preview never mutates, ``--yes`` routes every
    bucket to its manager with the right scope, one failure fails the
    command without dropping the rest, and the .deb path always goes
    through the staged review.
    """

    def _run(self, argv, stdout=None, stderr=None):
        with (
            patch("sys.stdout", stdout or io.StringIO()),
            patch("sys.stderr", stderr or io.StringIO()),
        ):
            return cli.run(argv)

    def test_a_preview_lists_files_and_installs_nothing(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "hero.flatpak"
            bundle.write_bytes(b"payload")
            appimage = Path(directory) / "Hero.AppImage"
            appimage.write_bytes(b"payload")

            with (
                patch(
                    "appector.managers.flatpak.install_flatpak_bundle_batch"
                ) as bundles,
                patch("appector.managers.appimage.install_appimage_batch") as apps,
            ):
                code = self._run(
                    ["install", str(bundle), str(appimage)],
                    stdout=stdout,
                )

        self.assertEqual(code, 100)  # found something real, act on it
        bundles.assert_not_called()
        apps.assert_not_called()
        self.assertIn("Nothing installed", stdout.getvalue())
        self.assertIn("hero.flatpak", stdout.getvalue())
        self.assertIn("Hero.AppImage", stdout.getvalue())
        self.assertIn("--yes", stdout.getvalue())

    def test_the_deb_preview_runs_the_real_staged_review(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        review = SimpleNamespace(
            summary="2 packages to install",
            simulation="Inst: hero 1.0",
            all_warnings=["hero: setuid file"],
            close=Mock(),
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "appector.managers.deb.review_deb_batch",
                return_value=(review, None),
            ),
        ):
            package = Path(directory) / "hero.deb"
            package.write_bytes(b"payload")
            with patch(
                "appector.managers.deb.install_deb_batch"
            ) as install:
                code = self._run(
                    ["install", str(package)], stdout=stdout, stderr=stderr
                )

        self.assertEqual(code, 100)
        install.assert_not_called()
        review.close.assert_called_once_with()  # staged copies swept away
        self.assertIn("2 packages to install", stdout.getvalue())
        self.assertIn("Inst: hero 1.0", stdout.getvalue())
        self.assertIn("setuid file", stderr.getvalue())

    def test_an_unsupported_file_is_a_usage_error(self):
        stderr = io.StringIO()
        code = self._run(["install", "/tmp/notes.txt"], stderr=stderr)

        self.assertEqual(code, 2)
        self.assertIn("notes.txt", stderr.getvalue())
        self.assertIn(".flatpak", stderr.getvalue())

    def test_yes_routes_every_bucket_to_its_manager(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            paths = {}
            for name in ("hero.deb", "hero.flatpakref", "hero.flatpak",
                         "Hero.AppImage"):
                path = Path(directory) / name
                path.write_bytes(b"payload")
                paths[name] = str(path)

            review = SimpleNamespace(
                staged_paths=["/staging/0000-hero.deb"],
                close=Mock(),
            )
            with (
                patch(
                    "appector.managers.deb.review_deb_batch",
                    return_value=(review, None),
                ),
                patch(
                    "appector.managers.deb.install_deb_batch",
                    return_value=(True, "DEB ok"),
                ) as debs,
                patch(
                    "appector.actions.install_flatpak_ref_batch",
                    return_value=(True, "ref ok", 1),
                ) as refs,
                patch(
                    "appector.managers.flatpak.install_flatpak_bundle_batch",
                    return_value=(True, "bundle ok", 1),
                ) as bundles,
                patch(
                    "appector.managers.appimage.install_appimage_batch",
                    return_value=(True, "appimage ok", 1),
                ) as apps,
            ):
                code = self._run(
                    ["install", *[paths[name] for name in paths], "--yes"],
                    stdout=stdout,
                )

        self.assertEqual(code, 0)
        debs.assert_called_once()
        self.assertEqual(debs.call_args.args[0], review.staged_paths)
        self.assertIs(debs.call_args.kwargs["review"], review)
        review.close.assert_called_once_with()
        # Default scope is per-user; AppImage has no scope concept.
        self.assertTrue(refs.call_args.kwargs["user_install"])
        self.assertTrue(bundles.call_args.kwargs["user_install"])
        self.assertNotIn("user_install", apps.call_args.kwargs)

    def test_the_system_flag_reaches_the_flatpak_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hero.flatpak"
            path.write_bytes(b"payload")
            with (
                patch(
                    "appector.managers.flatpak.install_flatpak_bundle_batch",
                    return_value=(True, "ok", 1),
                ) as bundles,
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ):
                code = cli.run(
                    ["install", str(path), "--yes", "--system"]
                )

        self.assertEqual(code, 0)
        self.assertFalse(bundles.call_args.kwargs["user_install"])

    def test_one_failure_fails_the_command_but_not_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            good = Path(directory) / "a.flatpak"
            good.write_bytes(b"payload")
            bad = Path(directory) / "b.flatpak"
            bad.write_bytes(b"payload")
            appimage = Path(directory) / "c.AppImage"
            appimage.write_bytes(b"payload")

            with (
                patch(
                    "appector.managers.flatpak.install_flatpak_bundle_batch",
                    return_value=(False, "error: broken", 0),
                ) as bundles,
                patch(
                    "appector.managers.appimage.install_appimage_batch",
                    return_value=(True, "ok", 1),
                ) as apps,
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ):
                code = cli.run(
                    ["install", str(bad), str(good), str(appimage), "--yes"]
                )

        self.assertEqual(code, 1)
        # The failed bucket carries both bundles (the batch itself
        # continues past a broken file — pinned in test_flatpak_bundles)
        # and the later bucket still ran.
        self.assertEqual(
            bundles.call_args.args[0], [str(bad), str(good)]
        )
        apps.assert_called_once()

    def test_the_json_install_reports_per_bucket_results(self):
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hero.flatpak"
            path.write_bytes(b"payload")
            with patch(
                "appector.managers.flatpak.install_flatpak_bundle_batch",
                return_value=(True, "Installed.", 1),
            ):
                code = self._run(
                    ["install", str(path), "--yes", "--json"], stdout=stdout
                )

        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["command"], "install")
        self.assertFalse(payload["preview"])
        self.assertEqual(payload["buckets"], {"bundle": [str(path)]})
        self.assertTrue(payload["results"]["bundle"]["success"])
        self.assertEqual(payload["results"]["bundle"]["message"], "Installed.")


class StdioPurityTests(unittest.TestCase):
    def test_the_scan_writes_nothing_but_json_to_stdout(self):
        # python-apt's Cache() reports progress at C level (raw fd 1),
        # which patching sys.stdout cannot see — a subprocess is the
        # only honest probe. The regression it guards (Cache() with its
        # default progress) printed "Reading package lists…" straight
        # into `list --json`, which jq rejects.
        repo_root = Path(__file__).resolve().parent.parent
        code = (
            "from appector.scanners import get_apt_source_map\n"
            "get_apt_source_map(['bash'])\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            capture_output=True,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"", result.stdout)


class NoGtkImportTests(unittest.TestCase):
    def test_the_headless_stack_never_imports_gi(self):
        # A subprocess, because the in-process suite has long since
        # imported gi elsewhere; this pins the real guarantee: the
        # command modules import on a machine without libadwaita.
        repo_root = Path(__file__).resolve().parent.parent
        code = (
            "import sys\n"
            "import appector.cli, appector.main\n"
            "import appector.scanners, appector.actions\n"
            "import appector.app_leftovers, appector.settings\n"
            "import appector.export, appector.plans, appector.helper_client\n"
            "import appector.install_paths\n"
            "import appector.managers.deb, appector.managers.flatpak\n"
            "import appector.managers.appimage\n"
            "bad = [\n"
            "    name for name in sys.modules\n"
            "    if name == 'gi' or name.startswith('gi.')\n"
            "    or name == 'appector.app'\n"
            "    or name.startswith('appector.ui')\n"
            "]\n"
            "assert not bad, bad\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
