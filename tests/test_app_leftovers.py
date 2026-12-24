"""Roadmap §13.6: folders left behind by applications that are gone.

The evidence rules are the point of this module. A folder is offered
only when the system's own records — dpkg's *status* database, flatpak's
registry, snapd's registry — say its application is gone, matched by
exact name. The tests pin both directions: real leftovers are found and
measured, and every trap found on a real machine is refused — a package
dpkg knows but never installed (``un``), an installed suite that owns
the folder's name, live Flatpak/Snap data, a path the keep list
protects, a folder swapped for a link between scan and delete.

No GTK needed: this is all subprocess parsing, walking and unlinking.
"""

import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from appector import app_leftovers
from appector.app_leftovers import (
    KIND_FLATPAK,
    KIND_PACKAGE,
    KIND_SNAP,
    Leftover,
)


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        ["dpkg-query"], returncode, stdout=stdout, stderr=stderr
    )


class DpkgStateTests(unittest.TestCase):
    """The evidence core: what dpkg's status database really says."""

    @staticmethod
    def _states(completed, which="/usr/bin/dpkg-query"):
        with patch.object(
            app_leftovers.shutil, "which", return_value=which
        ), patch.object(
            app_leftovers.subprocess, "run", return_value=completed
        ) as run:
            result = app_leftovers._dpkg_package_states()
        return result, run

    def test_installed_and_removed_split_by_exact_abbrev(self):
        result, _run = self._states(
            _completed(
                stdout=(
                    "ii \tfoo:amd64\n"  # installed (multiarch)
                    "rc \tbar\n"  # removed, configs remain
                    "rn \tcorge\n"  # purged
                    "un \tbaz\n"  # never installed — the trap
                    "iU \tqux\n"  # mid-install, not a leftover
                )
            )
        )
        installed, removed = result
        self.assertEqual(installed, {"foo"})
        # Multiarch collapses to one base name: they share one folder.
        self.assertEqual(removed, {"bar", "corge"})
        # "un" is dpkg's never-installed state: a folder named after one
        # proves nothing (zeitgeist/libreoffice on a real system).
        self.assertNotIn("baz", removed)
        self.assertNotIn("qux", removed)
        self.assertNotIn("baz", installed)

    def test_the_argv_is_fixed_and_carries_no_package_name(self):
        _result, run = self._states(_completed(stdout="ii \tfoo\n"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/dpkg-query")
        self.assertEqual(argv[1], "-W")
        # The format string is the only third argument: no name from
        # disk or from a request ever reaches argv.
        self.assertEqual(len(argv), 3)

    def test_a_missing_dpkg_fails_closed(self):
        with patch.object(app_leftovers.shutil, "which", return_value=None):
            with self.assertRaises(OSError):
                app_leftovers._dpkg_package_states()

    def test_a_failed_query_fails_closed(self):
        with patch.object(
            app_leftovers.shutil,
            "which",
            return_value="/usr/bin/dpkg-query",
        ), patch.object(
            app_leftovers.subprocess,
            "run",
            return_value=_completed(stderr="dpkg gave up", returncode=1),
        ):
            with self.assertRaises(OSError) as caught:
                app_leftovers._dpkg_package_states()
        self.assertIn("dpkg gave up", str(caught.exception))


class FindLeftoversTests(unittest.TestCase):
    """Detection through the public entry point, on a temp home."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        home_patcher = patch.dict(os.environ, {"HOME": home.name})
        home_patcher.start()
        self.addCleanup(home_patcher.stop)

    @staticmethod
    def _stub_dpkg(installed=(), removed=()):
        return patch.object(
            app_leftovers,
            "_dpkg_package_states",
            return_value=(set(installed), set(removed)),
        )

    def _folder(self, relative, file_bytes=4):
        path = self.home / relative
        path.mkdir(parents=True, exist_ok=True)
        if file_bytes:
            (path / "data.bin").write_bytes(b"x" * file_bytes)
        return path

    def test_a_removed_package_folder_is_offered_and_measured(self):
        target = self._folder(".config/oldapp")
        with self._stub_dpkg(removed={"oldapp"}):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(warnings, [])
        self.assertEqual(len(leftovers), 1)
        self.assertEqual(leftovers[0].kind, KIND_PACKAGE)
        self.assertEqual(leftovers[0].name, "oldapp")
        self.assertEqual(leftovers[0].path, str(target))
        self.assertEqual(leftovers[0].files, 1)
        self.assertEqual(leftovers[0].bytes, 4)

    def test_installed_unknown_and_linked_folders_are_never_offered(self):
        self._folder(".config/liveapp")
        self._folder(".config/random-tool")
        linked = self.home / ".config" / "linkedapp"
        linked.symlink_to(self.home / ".config" / "liveapp")
        with self._stub_dpkg(
            installed={"liveapp"}, removed={"linkedapp"}
        ):
            leftovers, _warnings = app_leftovers.find_leftovers()
        self.assertEqual(leftovers, [])

    def test_an_installed_suite_protects_the_folder_it_owns(self):
        # The real trap: libreoffice's folder next to an installed
        # libreoffice-core belongs to the installed suite.
        self._folder(".config/libreoffice")
        with self._stub_dpkg(
            removed={"libreoffice"}, installed={"libreoffice-core"}
        ):
            leftovers, _warnings = app_leftovers.find_leftovers()
        self.assertEqual(leftovers, [])

    def test_a_kept_path_is_never_offered(self):
        target = self._folder(".config/keptapp")
        with self._stub_dpkg(removed={"keptapp"}):
            leftovers, _warnings = app_leftovers.find_leftovers(
                keep=(str(target),)
            )
        self.assertEqual(leftovers, [])
        # An ancestor in the keep list protects it just the same.
        with self._stub_dpkg(removed={"keptapp"}):
            leftovers, _warnings = app_leftovers.find_leftovers(
                keep=(str(self.home / ".config"),)
            )
        self.assertEqual(leftovers, [])

    def test_a_folder_over_the_safety_cap_is_refused_with_a_warning(self):
        folder = self._folder(".config/bigapp")
        # Two files against a one-file cap: the preview must stop before
        # it counts the second, and the folder must not be offered.
        (folder / "extra.bin").write_bytes(b"y" * 4)
        with self._stub_dpkg(removed={"bigapp"}), patch.object(
            app_leftovers,
            "_LEFTOVER_RULE",
            replace(app_leftovers._LEFTOVER_RULE, max_files=1),
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(leftovers, [])
        self.assertTrue(
            any("safety limit" in note for note in warnings),
            warnings,
        )

    def test_flatpak_data_is_offered_only_for_unregistered_apps(self):
        self._folder(".var/app/org.example.Gone")
        self._folder(".var/app/org.example.Live")
        with self._stub_dpkg(), patch.object(
            app_leftovers,
            "_flatpak_installed_ids",
            return_value={"org.example.Live"},
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(warnings, [])
        self.assertEqual([item.name for item in leftovers], ["org.example.Gone"])
        self.assertEqual(leftovers[0].kind, KIND_FLATPAK)

    def test_an_unreadable_flatpak_registry_lists_nothing_but_says_so(self):
        self._folder(".var/app/org.example.Gone")
        with self._stub_dpkg(), patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=None
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(leftovers, [])
        self.assertTrue(
            any("Flatpak" in note for note in warnings), warnings
        )

    def test_without_flatpak_every_data_folder_is_a_leftover(self):
        # No flatpak binary means no flatpak: nothing can be installed,
        # and ~/.var/app is a tree only flatpak creates.
        self._folder(".var/app/org.example.Gone")
        with self._stub_dpkg(), patch.object(
            app_leftovers.shutil, "which", return_value=None
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(warnings, [])
        self.assertEqual(
            [item.name for item in leftovers], ["org.example.Gone"]
        )

    def test_snap_folders_follow_their_registry(self):
        self._folder("snap/gone-snap")
        self._folder("snap/live-snap")
        with self._stub_dpkg(), patch.object(
            app_leftovers, "_snap_installed_names", return_value={"live-snap"}
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(warnings, [])
        self.assertEqual([item.name for item in leftovers], ["gone-snap"])
        self.assertEqual(leftovers[0].kind, KIND_SNAP)

        with self._stub_dpkg(), patch.object(
            app_leftovers, "_snap_installed_names", return_value=None
        ):
            leftovers, warnings = app_leftovers.find_leftovers()
        self.assertEqual(leftovers, [])
        self.assertTrue(any("Snap" in note for note in warnings), warnings)


class CleanTests(unittest.TestCase):
    """Deletion: files, then links and empty folders, then the root."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "leftover"
        self.root.mkdir()

    @staticmethod
    def _leftover(path):
        return Leftover(path=str(path), kind=KIND_PACKAGE, name="oldapp")

    def test_clean_removes_files_links_empty_folders_and_the_root(self):
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file.txt").write_text(
            "data", encoding="utf-8"
        )
        (self.root / "empty").mkdir()
        # A link like snap's `current`: never followed, always removed.
        (self.root / "current").symlink_to(self.root / "sub")

        ok, files, size, message = app_leftovers.clean(
            self._leftover(self.root)
        )
        self.assertTrue(ok, message)
        self.assertEqual(files, 1)
        self.assertEqual(size, 4)
        self.assertEqual(message, "")
        self.assertFalse(self.root.exists(), "the emptied folder must go")

    def test_clean_keeps_a_kept_subtree(self):
        kept = self.root / "keep"
        kept.mkdir()
        (kept / "mine.txt").write_text("keep me", encoding="utf-8")
        (self.root / "doomed.txt").write_text("bye", encoding="utf-8")

        ok, files, _size, message = app_leftovers.clean(
            self._leftover(self.root), keep=(str(kept),)
        )
        self.assertTrue(ok, message)
        self.assertEqual(files, 1)
        self.assertTrue((kept / "mine.txt").exists())
        self.assertFalse((self.root / "doomed.txt").exists())
        self.assertTrue(
            self.root.exists(), "a folder holding kept content survives"
        )

    def test_clean_refuses_a_capped_pass_and_deletes_nothing(self):
        (self.root / "a.txt").write_text("aa", encoding="utf-8")
        (self.root / "b.txt").write_text("bb", encoding="utf-8")

        with patch.object(
            app_leftovers,
            "_LEFTOVER_RULE",
            replace(app_leftovers._LEFTOVER_RULE, max_files=1),
        ):
            ok, files, _size, message = app_leftovers.clean(
                self._leftover(self.root)
            )
        self.assertFalse(ok)
        self.assertEqual(files, 0)
        self.assertIn("safety limit", message)
        self.assertTrue((self.root / "a.txt").exists())
        self.assertTrue((self.root / "b.txt").exists())

    @unittest.skipIf(
        os.getuid() == 0, "root ignores directory permissions"
    )
    def test_clean_reports_entries_it_could_not_read(self):
        locked = self.root / "locked"
        locked.mkdir()
        (locked / "hidden.txt").write_text("x", encoding="utf-8")
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o755)

        ok, _files, _size, message = app_leftovers.clean(
            self._leftover(self.root)
        )
        self.assertTrue(ok)
        self.assertIn("could not be read", message)
        # The unreadable folder itself is untouched, root included.
        self.assertTrue(self.root.exists())


class ReverifyTests(unittest.TestCase):
    """The last gate: the system may change while the dialog is open."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "app"
        self.root.mkdir()
        self.leftover = Leftover(
            path=str(self.root), kind=KIND_FLATPAK, name="org.example.App"
        )

    def test_a_genuinely_gone_folder_passes(self):
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=set()
        ):
            still, warnings = app_leftovers.reverify([self.leftover])
        self.assertEqual(still, [self.leftover])
        self.assertEqual(warnings, [])

    def test_a_folder_whose_app_came_back_is_skipped(self):
        with patch.object(
            app_leftovers,
            "_flatpak_installed_ids",
            return_value={"org.example.App"},
        ):
            still, warnings = app_leftovers.reverify([self.leftover])
        self.assertEqual(still, [])
        self.assertIn("installed again", warnings[0])

    def test_a_package_folder_is_rechecked_against_the_suite(self):
        package = Leftover(
            path=str(self.root), kind=KIND_PACKAGE, name="libreoffice"
        )
        with patch.object(
            app_leftovers,
            "_dpkg_package_states",
            return_value=({"libreoffice-core"}, set()),
        ):
            still, warnings = app_leftovers.reverify([package])
        self.assertEqual(still, [])
        self.assertIn("installed again", warnings[0])

    def test_a_folder_that_became_a_link_is_skipped(self):
        link = self.root.with_name("app-link")
        link.symlink_to(self.root)
        swapped = Leftover(
            path=str(link), kind=KIND_FLATPAK, name="org.example.App"
        )
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=set()
        ):
            still, warnings = app_leftovers.reverify([swapped])
        self.assertEqual(still, [])
        self.assertIn("plain folder", warnings[0])

    def test_an_unreadable_registry_skips_that_kind_entirely(self):
        package = Leftover(
            path=str(self.root), kind=KIND_PACKAGE, name="oldapp"
        )
        with patch.object(
            app_leftovers,
            "_dpkg_package_states",
            side_effect=OSError("dpkg-query is not available."),
        ):
            still, warnings = app_leftovers.reverify([package])
        self.assertEqual(still, [])
        self.assertIn("could not be verified", warnings[0])


class CleanAfterRemovalTests(unittest.TestCase):
    """Auto-clean after uninstall: targeted, keep-aware, fail-closed."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        home_patcher = patch.dict(os.environ, {"HOME": home.name})
        home_patcher.start()
        self.addCleanup(home_patcher.stop)

    @staticmethod
    def _stub_dpkg(installed=(), removed=()):
        return patch.object(
            app_leftovers,
            "_dpkg_package_states",
            return_value=(set(installed), set(removed)),
        )

    def _folder(self, relative, file_bytes=4):
        path = self.home / relative
        path.mkdir(parents=True, exist_ok=True)
        if file_bytes:
            (path / "data.bin").write_bytes(b"x" * file_bytes)
        return path

    def test_flatpak_leftover_is_cleaned_after_removal(self):
        target = self._folder(".var/app/org.example.Gone")
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=set()
        ):
            folders, files, size, notes = app_leftovers.clean_after_removal(
                "Flatpak", "org.example.Gone"
            )
        self.assertEqual(folders, 1)
        self.assertEqual(files, 1)
        self.assertEqual(size, 4)
        self.assertEqual(notes, [])
        self.assertFalse(target.exists())

    def test_flatpak_leftover_is_kept_when_app_is_still_installed(self):
        target = self._folder(".var/app/org.example.Live")
        with patch.object(
            app_leftovers,
            "_flatpak_installed_ids",
            return_value={"org.example.Live"},
        ):
            folders, _files, _size, notes = app_leftovers.clean_after_removal(
                "Flatpak", "org.example.Live"
            )
        self.assertEqual(folders, 0)
        self.assertTrue(any("still installed" in n for n in notes))
        self.assertTrue(target.exists())

    def test_apt_leftover_is_cleaned_after_removal(self):
        target = self._folder(".config/oldapp")
        with self._stub_dpkg(removed={"oldapp"}):
            folders, files, size, notes = app_leftovers.clean_after_removal(
                "APT", "oldapp"
            )
        self.assertEqual(folders, 1)
        self.assertEqual(files, 1)
        self.assertFalse(target.exists())

    def test_apt_leftover_is_kept_when_package_is_still_installed(self):
        target = self._folder(".config/liveapp")
        with self._stub_dpkg(installed={"liveapp"}):
            folders, _files, _size, notes = app_leftovers.clean_after_removal(
                "APT", "liveapp"
            )
        self.assertEqual(folders, 0)
        self.assertTrue(any("still installed" in n for n in notes))
        self.assertTrue(target.exists())

    def test_kept_path_is_respected_in_auto_clean(self):
        target = self._folder(".config/keptapp")
        with self._stub_dpkg(removed={"keptapp"}):
            folders, _files, _size, _notes = app_leftovers.clean_after_removal(
                "APT", "keptapp", keep=(str(target),)
            )
        self.assertEqual(folders, 0)
        self.assertTrue(target.exists())

    def test_no_leftover_returns_zero(self):
        with self._stub_dpkg(removed={"nowhere"}):
            folders, files, size, notes = app_leftovers.clean_after_removal(
                "APT", "nowhere"
            )
        self.assertEqual((folders, files, size), (0, 0, 0))
        self.assertEqual(notes, [])

    def test_unknown_manager_is_reported(self):
        folders, _files, _size, notes = app_leftovers.clean_after_removal(
            "Unknown", "pkg"
        )
        self.assertEqual(folders, 0)
        self.assertTrue(any("Unsupported manager" in n for n in notes))

    def test_unreadable_flatpak_registry_fails_closed(self):
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=None
        ):
            folders, _files, _size, notes = app_leftovers.clean_after_removal(
                "Flatpak", "org.example.App"
            )
        self.assertEqual(folders, 0)
        self.assertTrue(any("could not be read" in n for n in notes))


class AutoCleanAfterTests(unittest.TestCase):
    """``auto_clean_after``: the one policy both removal paths share."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        home_patcher = patch.dict(os.environ, {"HOME": home.name})
        home_patcher.start()
        self.addCleanup(home_patcher.stop)

    @staticmethod
    def _values(**overrides):
        values = {
            "auto_clean_leftovers": True,
            "cleanup_keep_paths": [],
            "cleanup_min_age_hours": 0,
        }
        values.update(overrides)
        return values

    def _folder(self, relative, file_bytes=4):
        path = self.home / relative
        path.mkdir(parents=True, exist_ok=True)
        if file_bytes:
            (path / "data.bin").write_bytes(b"x" * file_bytes)
        return path

    def test_the_toggle_off_makes_it_a_no_op(self):
        target = self._folder(".var/app/org.example.Gone")
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=set()
        ):
            cleaned = app_leftovers.auto_clean_after(
                "Flatpak",
                "org.example.Gone",
                values=self._values(auto_clean_leftovers=False),
            )
        self.assertIsNone(cleaned)
        self.assertTrue(target.exists(), "a disabled toggle deletes nothing")

    def test_the_enabled_toggle_cleans_a_proven_leftover(self):
        target = self._folder(".var/app/org.example.Gone")
        with patch.object(
            app_leftovers, "_flatpak_installed_ids", return_value=set()
        ):
            cleaned = app_leftovers.auto_clean_after(
                "Flatpak", "org.example.Gone", values=self._values()
            )
        self.assertIsNotNone(cleaned)
        folders, files, size, _notes = cleaned
        self.assertEqual((folders, files, size), (1, 1, 4))
        self.assertFalse(target.exists())

    def test_only_package_backed_managers_reach_the_cleaner(self):
        # AppImage/Manual folders have no registry proof that they are
        # orphaned, and an empty identity proves nothing at all.
        self.assertIsNone(
            app_leftovers.auto_clean_after(
                "AppImage", "/opt/Gone.AppImage", values=self._values()
            )
        )
        self.assertIsNone(
            app_leftovers.auto_clean_after("Flatpak", "", values=self._values())
        )

    def test_the_keep_list_from_the_settings_travel(self):
        target = self._folder(".config/keptapp")
        with patch.object(
            app_leftovers,
            "_dpkg_package_states",
            return_value=(set(), {"keptapp"}),
        ):
            cleaned = app_leftovers.auto_clean_after(
                "APT",
                "keptapp",
                values=self._values(cleanup_keep_paths=[str(target)]),
            )
        self.assertIsNone(cleaned, "nothing removed reports as no-op")
        self.assertTrue(target.exists())

    def test_without_explicit_values_it_reads_the_settings_store(self):
        with patch.object(
            app_leftovers.settings,
            "current",
            return_value=self._values(auto_clean_leftovers=False),
        ):
            self.assertIsNone(
                app_leftovers.auto_clean_after("Flatpak", "org.example.Gone")
            )


if __name__ == "__main__":
    unittest.main()
