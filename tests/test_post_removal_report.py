"""Roadmap §14 N-8: the post-removal report.

A batch removal's receipt answers the three questions its results
dialog cannot: what was removed, what the keep list protected, what
residual configuration was intentionally left — as one private (0600)
file in the state directory, each section pointing at the flow that can
still clean it.

Everything here is gi-free: the controller gathers the data on its
worker thread and only the saved path reaches the UI.
"""

import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import app_leftovers, post_removal_report
from appector.paths import state_dir


class BuildReportTests(unittest.TestCase):
    """The rendered text: three sections, each with its real pointer."""

    def test_every_section_names_the_flow_that_can_still_clean(self):
        text = post_removal_report.build_report(
            removed=[("Browser", "APT", "browser")],
            protected=[("Browser", "/home/u/.config/browser")],
            residuals=[("browser", ["/etc/browser/browser.rc"])],
            generated="2026-12-26 15:40",
        )

        self.assertIn("Appector post-removal report", text)
        self.assertIn("Generated: 2026-12-26 15:40", text)
        self.assertIn("Removed applications (1)", text)
        self.assertIn("  Browser (APT)", text)
        self.assertIn("Protected by your keep list (1)", text)
        self.assertIn("  /home/u/.config/browser \u2014 Browser", text)
        self.assertIn(
            "Residual configuration left in place (1 package, 1 file)", text
        )
        self.assertIn("  browser: /etc/browser/browser.rc", text)

        # Each section carries its "clean now" line, and the sections
        # stay in the report's fixed order.
        pointers = [
            post_removal_report.REMOVED_HINT,
            post_removal_report.PROTECTED_HINT,
            post_removal_report.RESIDUALS_HINT,
        ]
        positions = [text.index(pointer) for pointer in pointers]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("Clean up\u2026", text)

    def test_empty_sections_say_none_and_offer_nothing_to_clean(self):
        text = post_removal_report.build_report(
            removed=[], protected=[], residuals=[]
        )

        self.assertIn("Removed applications (0)", text)
        self.assertIn("Protected by your keep list (0)", text)
        self.assertIn("Residual configuration left in place", text)
        self.assertEqual(text.count("  (none)"), 3)
        # A pointer to clean nothing is noise.
        self.assertNotIn("Clean now:", text)

    def test_long_conffile_lists_are_counted_not_dumped(self):
        paths = [f"/etc/pkg/conf-{index}" for index in range(30)]
        text = post_removal_report.build_report(
            removed=[("Pkg", "APT", "pkg")],
            protected=[],
            residuals=[("pkg", paths)],
        )

        self.assertIn("\u2026and 20 more", text)
        self.assertIn("/etc/pkg/conf-9", text)
        self.assertNotIn("/etc/pkg/conf-29", text)
        self.assertIn("(1 package, 30 files)", text)


class WriteReportTests(unittest.TestCase):
    """Saved privately, never overwritten, pruned to the newest few."""

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env_patcher = patch.dict(os.environ, {"XDG_STATE_HOME": state.name})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_report_is_saved_private_under_the_state_dir(self):
        path = post_removal_report.write_report("body\n")

        self.assertEqual(path.parent, state_dir() / "removal-reports")
        self.assertEqual(path.read_text(encoding="utf-8"), "body\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE(path.parent.stat().st_mode), 0o700
        )

    def test_two_reports_in_the_same_second_do_not_overwrite(self):
        first = post_removal_report.write_report("one\n")
        second = post_removal_report.write_report("two\n")

        self.assertNotEqual(first, second)
        self.assertEqual(first.read_text(encoding="utf-8"), "one\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "two\n")

    def test_only_the_newest_reports_are_kept(self):
        base = 1_700_000_000
        last = base + post_removal_report.REPORT_KEEP + 4
        for index in range(post_removal_report.REPORT_KEEP + 5):
            post_removal_report.write_report("x\n", now=base + index)

        reports = sorted(
            (state_dir() / post_removal_report.REPORT_DIR_NAME).glob(
                "removal-*.txt"
            )
        )
        self.assertEqual(len(reports), post_removal_report.REPORT_KEEP)
        # The survivors are the newest ones — the oldest are gone.
        newest = time.strftime(
            "%Y%m%d-%H%M%S", time.localtime(last)
        )
        self.assertEqual(reports[-1].name, f"removal-{newest}.txt")
        self.assertEqual(reports[-1].read_text(encoding="utf-8"), "x\n")


class RemovalCandidateTests(unittest.TestCase):
    """The extracted candidate rules (shared by auto-clean and N-8)."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env_patcher = patch.dict(os.environ, {"HOME": home.name})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    @staticmethod
    def _stub_dpkg(installed=(), removed=()):
        return patch.object(
            app_leftovers,
            "_dpkg_package_states",
            return_value=(set(installed), set(removed)),
        )

    def _folder(self, relative):
        path = self.home / relative
        path.mkdir(parents=True, exist_ok=True)
        (path / "data.bin").write_bytes(b"x" * 4)
        return path

    def test_candidates_are_returned_without_touching_them(self):
        target = self._folder(".config/oldapp")
        with self._stub_dpkg(removed={"oldapp"}):
            candidates, notes = app_leftovers.removal_candidates(
                "APT", "oldapp"
            )

        self.assertEqual(notes, [])
        self.assertEqual(
            candidates, [(str(target), app_leftovers.KIND_PACKAGE, "oldapp")]
        )
        self.assertTrue(target.exists())

    def test_a_still_present_identity_stops_with_a_note(self):
        self._folder(".config/liveapp")
        with self._stub_dpkg(installed={"liveapp"}):
            candidates, notes = app_leftovers.removal_candidates(
                "APT", "liveapp"
            )

        self.assertEqual(candidates, [])
        self.assertTrue(any("still installed" in note for note in notes))

    def test_unknown_manager_stops_with_a_note(self):
        candidates, notes = app_leftovers.removal_candidates(
            "Mystery", "pkg"
        )

        self.assertEqual(candidates, [])
        self.assertTrue(any("Unsupported manager" in note for note in notes))

    def test_protected_after_removal_lists_only_the_kept_candidates(self):
        kept = self._folder(".config/keptapp")
        with self._stub_dpkg(removed={"keptapp"}):
            listed = app_leftovers.protected_after_removal(
                "APT", "keptapp", keep=(str(kept),)
            )

        self.assertEqual(listed, [str(kept)])

    def test_an_empty_keep_list_protects_nothing_and_skips_the_scan(self):
        self._folder(".config/anyapp")
        with patch.object(
            app_leftovers,
            "_dpkg_package_states",
            side_effect=AssertionError("the registry must not be read"),
        ):
            self.assertEqual(
                app_leftovers.protected_after_removal(
                    "APT", "anyapp", keep=()
                ),
                [],
            )


class SaveForBatchTests(unittest.TestCase):
    """Gathering: only successes, only what the system really says."""

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env_patcher = patch.dict(os.environ, {"XDG_STATE_HOME": state.name})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    @staticmethod
    def _app(manager="APT", package_id="pkg", name="Pkg"):
        return SimpleNamespace(
            manager=manager, package_id=package_id, name=name
        )

    def test_a_batch_with_no_success_saves_nothing(self):
        results = [(self._app(), False, "boom")]

        self.assertIsNone(
            post_removal_report.save_for_batch(results, keep=())
        )
        reports = list(
            (state_dir() / post_removal_report.REPORT_DIR_NAME).glob(
                "removal-*.txt"
            )
        )
        self.assertEqual(reports, [])

    def test_the_report_covers_removed_protected_and_residuals(self):
        conffile = tempfile.NamedTemporaryFile(suffix="rc", delete=False)
        self.addCleanup(lambda: os.unlink(conffile.name))
        conffile.close()

        results = [
            (self._app(), True, "Removed"),
            (self._app(manager="Flatpak", package_id="org.X", name="X"),
             True, "Removed"),
            (self._app(name="Failed"), False, "boom"),
        ]

        with patch.object(
            app_leftovers,
            "protected_after_removal",
            return_value=["/home/u/.config/pkg"],
        ) as protected, patch.object(
            post_removal_report.residual,
            "get_residual_conffile_details",
            return_value={"pkg": [conffile.name]},
        ) as conffiles:
            path = post_removal_report.save_for_batch(
                results, keep=("/home/u/.config/pkg",)
            )

        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("Removed applications (2)", text)
        self.assertIn("  Pkg (APT)", text)
        self.assertIn("  X (Flatpak)", text)
        # The failed row is not "removed".
        self.assertNotIn("Failed", text)
        self.assertIn("/home/u/.config/pkg", text)
        self.assertIn(conffile.name, text)

        # The keep list reaches the candidate check for every success.
        protected.assert_any_call(
            "APT", "pkg", keep=("/home/u/.config/pkg",)
        )
        # Conffiles are dpkg's business: only the APT identity asks.
        self.assertEqual(
            conffiles.call_args.args[0], ["pkg"]
        )

    def test_a_conffile_that_is_already_gone_is_not_reported(self):
        results = [(self._app(), True, "Removed")]

        with patch.object(
            app_leftovers, "protected_after_removal", return_value=[]
        ), patch.object(
            post_removal_report.residual,
            "get_residual_conffile_details",
            return_value={
                "pkg": ["/nonexistent/appector-conffile", ]
            },
        ):
            path = post_removal_report.save_for_batch(results, keep=())

        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("Residual configuration left in place", text)
        self.assertNotIn("/nonexistent/appector-conffile", text)
        # Both empty sections say so; the removed section does not.
        self.assertEqual(text.count("  (none)"), 2)


if __name__ == "__main__":
    unittest.main()
