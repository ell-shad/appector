"""Changelog fetch and pane (roadmap §14 N-12).

Two layers, one per class:

* ``changelog.fetch`` — command construction, the Flatpak ref
  resolution, and every refusal (no tool, no remote, no changelog) as
  pure subprocess tests: nothing here needs a display;
* ``ChangelogDialog`` — the pane fills from the fetch's callbacks and
  reports a failure inside itself instead of losing the dialog.
"""

import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from appector import changelog
from appector.changelog import ChangelogUnavailable

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")

    from gi.repository import Gtk

    from appector.ui import changelog_dialog
    from appector.ui.changelog_dialog import ChangelogDialog

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


def _result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout,
                           stderr=stderr)


class SupportTests(unittest.TestCase):
    def test_only_the_managers_with_a_changelog_are_offered(self):
        self.assertTrue(changelog.supports("APT"))
        self.assertTrue(changelog.supports("flatpak"))
        self.assertFalse(changelog.supports("Snap"))
        self.assertFalse(changelog.supports(""))
        self.assertFalse(changelog.supports(None))

    def test_the_scope_flag_covers_both_named_and_custom_installations(self):
        self.assertEqual(changelog.flatpak_scope_flag("user"), "--user")
        self.assertEqual(changelog.flatpak_scope_flag("system"), "--system")
        self.assertEqual(
            changelog.flatpak_scope_flag("myinst"), "--installation=myinst"
        )
        self.assertIsNone(changelog.flatpak_scope_flag(""))
        self.assertIsNone(changelog.flatpak_scope_flag(None))


class AptFetchTests(unittest.TestCase):
    def test_the_changelog_is_fetched_with_a_silent_pager(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/apt"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(stdout="bash (5.3) stonking\n"),
        ) as run:
            text = changelog.fetch("APT", "bash")

        self.assertIn("bash (5.3)", text)
        command = run.call_args.args[0]
        # -qq: apt's own acquire progress ("Get:1 …") would otherwise
        # sit in the pane above the changelog text.
        self.assertEqual(
            command, ["/usr/bin/apt", "-qq", "changelog", "bash"]
        )

        kwargs = run.call_args.kwargs
        # apt pages through sensible-pager: a captured pipe must come
        # back as plain text, never as a spawned pager.
        self.assertEqual(kwargs["env"]["PAGER"], "cat")
        self.assertEqual(kwargs["env"]["APT_PAGER"], "cat")
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], changelog.TIMEOUT)

    def test_apt_get_is_the_fallback_when_apt_is_absent(self):
        def which(name):
            return None if name == "apt" else "/usr/bin/apt-get"

        with patch(
            "appector.changelog.shutil.which", side_effect=which
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(stdout="text\n"),
        ) as run:
            changelog.fetch("APT", "bash")

        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/apt-get", "-qq", "changelog", "bash"],
        )

    def test_no_apt_at_all_is_reported_not_raised_raw(self):
        with patch("appector.changelog.shutil.which", return_value=None):
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("APT", "bash")
        self.assertIn("not installed", str(caught.exception))

    def test_a_failed_command_surfaces_its_first_line(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/apt"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(
                returncode=100, stderr="E: Unable to locate package nope\n"
            ),
        ):
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("APT", "nope")
        self.assertEqual(str(caught.exception), "E: Unable to locate package nope")

    def test_a_stuck_mirror_times_out_with_a_sentence(self):
        expired = subprocess.TimeoutExpired(cmd=["apt"], timeout=60)
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/apt"
        ), patch(
            "appector.changelog.subprocess.run", side_effect=expired
        ):
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("APT", "bash")
        self.assertIn("timed out", str(caught.exception))

    def test_empty_output_is_still_a_failure(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/apt"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(stdout="  \n"),
        ):
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("APT", "bash")
        self.assertIn("no changelog text", str(caught.exception))


class FlatpakFetchTests(unittest.TestCase):
    def test_the_log_is_queried_for_the_installed_ref_and_origin(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            side_effect=[
                _result(stdout="org.mozilla.firefox/x86_64/stable\n"),
                _result(stdout="Subject: Ship Firefox 148\n"),
            ],
        ) as run:
            text = changelog.fetch(
                "Flatpak",
                "org.mozilla.firefox",
                scope="system",
                remote="flathub",
            )

        self.assertIn("Ship Firefox 148", text)
        commands = [call.args[0] for call in run.call_args_list]
        # The id alone can name several branches: resolve it to the
        # installed ref first, then ask the remote for its log.
        self.assertEqual(
            commands[0],
            [
                "/usr/bin/flatpak",
                "info",
                "--show-ref",
                "--system",
                "org.mozilla.firefox",
            ],
        )
        self.assertEqual(
            commands[1],
            [
                "/usr/bin/flatpak",
                "remote-info",
                "--log",
                "--system",
                "flathub",
                "org.mozilla.firefox/x86_64/stable",
            ],
        )

    def test_an_already_full_ref_skips_the_probe(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(stdout="Subject: Ship\n"),
        ) as run:
            changelog.fetch(
                "Flatpak",
                "org.foo.Bar/x86_64/stable",
                scope="user",
                remote="flathub",
            )

        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/flatpak",
                "remote-info",
                "--log",
                "--user",
                "flathub",
                "org.foo.Bar/x86_64/stable",
            ],
        )

    def test_the_ref_the_check_read_travels_and_spares_the_probe(self):
        # The update check reads the exact ref off remote-ls; with it
        # in hand the pane queries the remote in one command — no
        # id→ref guesswork, no ambiguity for multi-branch runtimes.
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(stdout="Subject: Ship\n"),
        ) as run:
            changelog.fetch(
                "Flatpak",
                "org.gnome.Platform",
                scope="system",
                remote="flathub",
                ref="runtime/org.gnome.Platform/x86_64/47",
            )

        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/flatpak",
                "remote-info",
                "--log",
                "--system",
                "flathub",
                "runtime/org.gnome.Platform/x86_64/47",
            ],
        )

    def test_a_ref_that_is_not_a_ref_falls_back_to_the_probe(self):
        # A bare id (no slash) is no ref at all: the grid path sends
        # one, and the probe resolves it against what is installed.
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            side_effect=[
                _result(stdout="org.foo.Bar/x86_64/stable\n"),
                _result(stdout="Subject: Ship\n"),
            ],
        ) as run:
            changelog.fetch(
                "Flatpak", "org.foo.Bar", scope="user",
                remote="flathub", ref="org.foo.Bar",
            )

        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0],
            [
                "/usr/bin/flatpak",
                "info",
                "--show-ref",
                "--user",
                "org.foo.Bar",
            ],
        )

    def test_no_origin_remote_refuses_before_any_command_runs(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch("appector.changelog.subprocess.run") as run:
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("Flatpak", "org.foo.Bar", remote="")

        self.assertIn("origin remote", str(caught.exception))
        run.assert_not_called()

    def test_a_failed_probe_reports_its_line_and_stops(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            return_value=_result(
                returncode=1, stderr="error: Not installed\n"
            ),
        ) as run:
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch(
                    "Flatpak", "org.foo.Bar", scope="user",
                    remote="flathub",
                )

        self.assertEqual(str(caught.exception), "error: Not installed")
        self.assertEqual(run.call_count, 1)

    def test_no_flatpak_is_reported_not_raised_raw(self):
        with patch("appector.changelog.shutil.which", return_value=None):
            with self.assertRaises(ChangelogUnavailable) as caught:
                changelog.fetch("Flatpak", "org.foo.Bar", remote="flathub")
        self.assertIn("not installed", str(caught.exception))

    def test_a_custom_installation_travels_as_its_own_flag(self):
        with patch(
            "appector.changelog.shutil.which", return_value="/usr/bin/flatpak"
        ), patch(
            "appector.changelog.subprocess.run",
            side_effect=[
                _result(stdout="org.foo.Bar/x86_64/stable\n"),
                _result(stdout="Subject: Ship\n"),
            ],
        ) as run:
            changelog.fetch(
                "Flatpak", "org.foo.Bar", scope="kiosk", remote="internal"
            )

        self.assertEqual(
            run.call_args_list[1].args[0],
            [
                "/usr/bin/flatpak",
                "remote-info",
                "--log",
                "--installation=kiosk",
                "internal",
                "org.foo.Bar/x86_64/stable",
            ],
        )


class RefusalTests(unittest.TestCase):
    def test_managers_without_a_changelog_say_so_up_front(self):
        for manager in ("Snap", "AppImage", "Manual", ""):
            with self.subTest(manager=manager):
                with self.assertRaises(ChangelogUnavailable) as caught:
                    changelog.fetch(manager, "thing")
                self.assertIn("do not carry a changelog", str(caught.exception))

    def test_an_option_shaped_id_never_reaches_a_command(self):
        for bad in ("", "-x", "--log", "-"):
            with self.subTest(bad=bad):
                with patch("appector.changelog.subprocess.run") as run:
                    with self.assertRaises(ChangelogUnavailable) as caught:
                        changelog.fetch("APT", bad)
                self.assertIn("not a package name", str(caught.exception))
                run.assert_not_called()


@unittest.skipUnless(GTK_AVAILABLE, "Gtk is unavailable")
class ChangelogDialogTests(unittest.TestCase):
    """The pane: it fills from the fetch's callbacks, or explains."""

    def setUp(self):
        self.parent = Gtk.Window()
        self.addCleanup(self.parent.destroy)

    def _open(self, manager="APT", package_id="bash", scope=None,
              remote=None, ref=None):
        with patch("appector.ui.changelog_dialog.run_async") as run_async:
            dialog = ChangelogDialog(
                self.parent, manager, package_id, scope, remote, ref
            )
        return dialog, run_async.call_args.kwargs

    def test_the_pane_fills_when_the_fetch_returns(self):
        dialog, callbacks = self._open()
        self.addCleanup(dialog.force_close)

        self.assertEqual(callbacks["name"], "changelog-fetch")
        # The pane opens instantly with an honest status line.
        self.assertEqual(dialog._status.get_label(), "Fetching the changelog…")
        self.assertTrue(dialog._status.get_visible())

        callbacks["on_done"]("bash (5.3) stonking; urgency=medium")

        self.assertFalse(dialog._status.get_visible())
        buffer = dialog._text.get_buffer()
        text = buffer.get_text(
            buffer.get_start_iter(), buffer.get_end_iter(), False
        )
        self.assertIn("stonking", text)

    def test_a_failure_is_reported_inside_the_pane(self):
        dialog, callbacks = self._open()
        self.addCleanup(dialog.force_close)

        callbacks["on_error"](
            ChangelogUnavailable("snapd publishes no changelog")
        )

        self.assertTrue(dialog._status.get_visible())
        self.assertIn("snapd publishes no changelog", dialog._status.get_label())
        self.assertTrue(dialog._status.has_css_class("error"))
        self.assertFalse(dialog._text.get_visible())

    def test_show_changelog_presents_the_pane_with_its_routing_data(self):
        with patch("appector.ui.changelog_dialog.run_async"), patch(
            "appector.ui.changelog_dialog.ChangelogDialog"
        ) as pane:
            shown = changelog_dialog.show_changelog(
                self.parent, "Flatpak", "org.foo.Bar", "system", "flathub",
                "app/org.foo.Bar/x86_64/stable",
            )

        pane.assert_called_once_with(
            self.parent, "Flatpak", "org.foo.Bar", "system", "flathub",
            "app/org.foo.Bar/x86_64/stable",
        )
        pane.return_value.present.assert_called_once_with(self.parent)
        self.assertIs(shown, pane.return_value)

    def test_the_fetch_receives_every_piece_of_routing_data(self):
        dialog, _callbacks = self._open(
            manager="Flatpak",
            package_id="org.foo.Bar",
            scope="system",
            remote="flathub",
            ref="app/org.foo.Bar/x86_64/stable",
        )
        self.addCleanup(dialog.force_close)

        with patch("appector.ui.changelog_dialog.changelog.fetch") as fetch:
            dialog._fetch()

        fetch.assert_called_once_with(
            "Flatpak",
            "org.foo.Bar",
            "system",
            "flathub",
            "app/org.foo.Bar/x86_64/stable",
        )


if __name__ == "__main__":
    unittest.main()
