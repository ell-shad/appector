"""Tests for scripts/auto_release.py.

The register, the weekly threshold and the metadata preparation are the
three parts of the automatic release; each is pinned here so a change to
the classifier cannot silently start counting (or dropping) changes,
and so `prepare` always produces files the rest of the release machinery
accepts — a changelog `scripts/release-notes.py` can render and a
metainfo file that stays well-formed.
"""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "auto_release.py"
RELEASE_NOTES = REPO_ROOT / "scripts" / "release-notes.py"

_spec = importlib.util.spec_from_file_location("auto_release", SCRIPT)
auto_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(auto_release)

_notes_spec = importlib.util.spec_from_file_location(
    "release_notes", RELEASE_NOTES
)
release_notes = importlib.util.module_from_spec(_notes_spec)
_notes_spec.loader.exec_module(release_notes)

NOW = "2026-12-31T12:00:00+00:00"
LAST_RELEASE = "2026-12-30T18:11:27+00:00"


def run_main(argv):
    """Run the CLI and return its parsed JSON stdout."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        auto_release.main(argv)
    return json.loads(out.getvalue())


def entry(number, kind, merged_at, title=None):
    return {
        "number": number,
        "title": title or f"Change {number}",
        "html_url": f"https://example.test/{number}",
        "merged_at": merged_at,
        "kind": kind,
        "labels": [],
    }


# The decision PrepareTests prepares: a minor release of four
# qualifying entries covering every changelog section.
PREPARE_DECISION = {
    "should_release": True,
    "current_version": "0.7.0",
    "version": "0.8.0",
    "bump": "minor",
    "entries": [
        entry(21, "feature", "2026-12-31T09:00:00+00:00", "Add a widget"),
        entry(
            22,
            "gui",
            "2026-12-31T10:00:00+00:00",
            "Rework the header & spacing",
        ),
        entry(23, "fix", "2026-12-31T11:00:00+00:00", "Fix the list"),
        entry(
            24,
            "serious-fix",
            "2026-12-31T11:30:00+00:00",
            "Fix the crash on start",
        ),
    ],
}


class ClassifyTests(unittest.TestCase):
    def test_labels_decide_before_titles(self):
        cases = [
            (["serious"], "Fix the dialog", "serious-fix"),
            (["security"], "Fix the dialog", "serious-fix"),
            (["enhancement"], "Fix the dialog", "feature"),
            (["feature"], "Something else", "feature"),
            (["gui"], "Tidy up", "gui"),
            (["accessibility"], "Tidy up", "gui"),
            (["bug"], "Improve the dialog", "fix"),
            (["documentation"], "Ship it", "docs"),
            (["github_actions"], "Ship it", "chore"),
            (["dependencies"], "Ship it", "chore"),
        ]
        for labels, title, expected in cases:
            with self.subTest(labels=labels, title=title):
                self.assertEqual(auto_release.classify(title, labels), expected)

    def test_label_precedence(self):
        self.assertEqual(
            auto_release.classify("Anything", "enhancement,bug"), "feature"
        )
        self.assertEqual(
            auto_release.classify("Anything", "serious,enhancement"),
            "serious-fix",
        )
        self.assertEqual(
            auto_release.classify("Anything", "bug,documentation"), "fix"
        )

    def test_release_titles_are_not_changes(self):
        self.assertEqual(auto_release.classify("Release v0.8.0", ""), "release")

    def test_fix_titles_without_labels(self):
        for title in ("Fix the dialog layout", "Hotfix the installer"):
            with self.subTest(title=title):
                self.assertEqual(auto_release.classify(title, ""), "fix")

    def test_fix_titles_naming_the_serious_class(self):
        for title in (
            "Fix the crash on startup",
            "Fix the hang in the review dialog",
            "Fix data loss when purging",
            "Fix the dead Remove button",
            "Fix the stuck estimate row",
        ):
            with self.subTest(title=title):
                self.assertEqual(
                    auto_release.classify(title, ""), "serious-fix"
                )

    def test_a_serious_label_does_not_need_a_fix_title(self):
        self.assertEqual(
            auto_release.classify("Rewrite the scan pipeline", "serious"),
            "serious-fix",
        )

    def test_feature_and_docs_titles_without_labels(self):
        self.assertEqual(auto_release.classify("Add a header button", ""), "feature")
        self.assertEqual(
            auto_release.classify("Document the release flow", ""), "docs"
        )

    def test_unrecognised_titles_are_chores_and_never_count(self):
        for title in (
            "Stream the batch removal live",
            "Keep the chooser open between cleaners",
            "Run the full GTK suite on every PR",
        ):
            with self.subTest(title=title):
                kind = auto_release.classify(title, "")
                self.assertEqual(kind, "chore")
                self.assertNotIn(kind, auto_release.QUALIFYING_KINDS)

    def test_labels_are_normalised(self):
        self.assertEqual(
            auto_release.classify("Anything", " GUI , Bug "), "gui"
        )


class BumpVersionTests(unittest.TestCase):
    def test_minor_resets_patch(self):
        self.assertEqual(auto_release.bump_version("0.7.0", "minor"), "0.8.0")

    def test_patch_increments(self):
        self.assertEqual(auto_release.bump_version("0.7.0", "patch"), "0.7.1")

    def test_refuses_a_non_semver_version(self):
        with self.assertRaises(SystemExit):
            auto_release.bump_version("0.7", "patch")


class BatchSelectionTests(unittest.TestCase):
    def select(self, entries):
        return auto_release.select_batch(
            entries,
            auto_release.parse_timestamp(LAST_RELEASE),
            auto_release.parse_timestamp(NOW),
        )

    def test_only_entries_after_the_last_release_and_inside_the_window(self):
        batch = self.select(
            [
                entry(1, "fix", "2026-12-31T09:00:00+00:00"),  # in scope
                entry(2, "fix", "2026-12-30T17:00:00+00:00"),  # before tag
                entry(3, "fix", "2026-12-20T09:00:00+00:00"),  # too old
            ]
        )
        self.assertEqual([item["number"] for item in batch], [1])

    def test_a_non_qualifying_entry_can_be_in_the_batch(self):
        # Being in the batch says nothing about counting; the decision
        # filters by kind. A release pull request merged after its own
        # tag's commit date lands here and must not count.
        batch = self.select([entry(1, "release", "2026-12-31T09:00:00+00:00")])
        self.assertEqual(len(batch), 1)


class DecideTests(unittest.TestCase):
    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)
        (self.root / "appector").mkdir()
        (self.root / "appector" / "__init__.py").write_text(
            '__version__ = "0.7.0"\n', encoding="utf-8"
        )
        self.register = self.root / "register.json"
        self._write_register([])

    def _write_register(self, entries):
        self.register.write_text(
            json.dumps({"schema": 1, "entries": entries}), encoding="utf-8"
        )

    def decide(self, entries=None, now=NOW, last_release=LAST_RELEASE):
        if entries is not None:
            self._write_register(entries)
        return run_main(
            [
                "decide",
                "--last-release-date",
                last_release,
                "--now",
                now,
                "--register",
                str(self.register),
                "--repo-root",
                str(self.root),
            ]
        )

    def test_no_register_never_releases(self):
        self.register.unlink()
        decision = self.decide()
        self.assertFalse(decision["should_release"])
        self.assertIsNone(decision["version"])

    def test_three_fixes_alone_are_not_enough_without_a_substantive_one(self):
        entries = [
            entry(number, "fix", "2026-12-31T09:00:00+00:00")
            for number in (1, 2, 3)
        ]
        decision = self.decide(entries)
        self.assertFalse(decision["should_release"])

    def test_two_qualifying_changes_are_below_the_threshold(self):
        entries = [
            entry(1, "feature", "2026-12-31T09:00:00+00:00"),
            entry(2, "gui", "2026-12-31T10:00:00+00:00"),
        ]
        decision = self.decide(entries)
        self.assertFalse(decision["should_release"])

    def test_three_qualifying_with_a_substantive_one_releases_a_minor(self):
        entries = [
            entry(1, "fix", "2026-12-31T09:00:00+00:00"),
            entry(2, "fix", "2026-12-31T10:00:00+00:00"),
            entry(3, "feature", "2026-12-31T11:00:00+00:00"),
        ]
        decision = self.decide(entries)
        self.assertTrue(decision["should_release"])
        self.assertEqual(decision["bump"], "minor")
        self.assertEqual(decision["version"], "0.8.0")
        self.assertEqual(decision["counts"], {"batch": 3, "qualifying": 3, "substantive": 1})

    def test_a_serious_fix_counts_as_substantive_but_bumps_patch(self):
        entries = [
            entry(1, "fix", "2026-12-31T09:00:00+00:00"),
            entry(2, "fix", "2026-12-31T10:00:00+00:00"),
            entry(3, "serious-fix", "2026-12-31T11:00:00+00:00"),
        ]
        decision = self.decide(entries)
        self.assertTrue(decision["should_release"])
        self.assertEqual(decision["bump"], "patch")
        self.assertEqual(decision["version"], "0.7.1")

    def test_a_gui_change_counts_as_substantive_and_minor(self):
        entries = [
            entry(1, "fix", "2026-12-31T09:00:00+00:00"),
            entry(2, "fix", "2026-12-31T10:00:00+00:00"),
            entry(3, "gui", "2026-12-31T11:00:00+00:00"),
        ]
        decision = self.decide(entries)
        self.assertTrue(decision["should_release"])
        self.assertEqual(decision["bump"], "minor")

    def test_chores_never_count(self):
        entries = [
            entry(number, "chore", "2026-12-31T09:00:00+00:00")
            for number in (1, 2, 3, 4, 5)
        ]
        decision = self.decide(entries)
        self.assertFalse(decision["should_release"])

    def test_entries_merged_before_the_last_release_are_released_already(self):
        entries = [
            entry(number, "feature", "2026-12-29T09:00:00+00:00")
            for number in (1, 2, 3)
        ]
        decision = self.decide(entries)
        self.assertFalse(decision["should_release"])

    def test_entries_outside_the_seven_day_window_are_ignored(self):
        # After the last release (so not already shipped) but older than
        # the window: three stale features must not trigger a release.
        entries = [
            entry(number, "feature", "2026-12-20T09:00:00+00:00")
            for number in (1, 2, 3)
        ]
        decision = self.decide(
            entries, last_release="2026-12-01T00:00:00+00:00"
        )
        self.assertFalse(decision["should_release"])


class PrepareTests(unittest.TestCase):
    METAINFO = """\
<?xml version="1.0" encoding="UTF-8"?>
<component type="desktop-application">
  <id>com.appector.appector</id>
  <releases>
    <release version="0.7.0" date="2026-12-30">
      <description>
        <p>The previous release.</p>
        <ul>
          <li>Old item.</li>
        </ul>
      </description>
    </release>
  </releases>
</component>
"""
    CHANGELOG = """\
# Changelog

Intro text.

## [0.7.0] - 2026-12-30

### Added

- The previous feature.
"""

    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)
        (self.root / "appector").mkdir()
        (self.root / "appector" / "__init__.py").write_text(
            '__version__ = "0.7.0"\n', encoding="utf-8"
        )
        (self.root / "CHANGELOG.md").write_text(self.CHANGELOG, encoding="utf-8")
        (self.root / "SECURITY.md").write_text(
            "Appector publishes full releases only; the newest published "
            "release is\n**v0.7.0**. Upgrade through the APT repository.\n",
            encoding="utf-8",
        )
        metainfo = self.root / "assets" / "metainfo"
        metainfo.mkdir(parents=True)
        (metainfo / "com.appector.appector.metainfo.xml").write_text(
            self.METAINFO, encoding="utf-8"
        )
        self.decision = self.root / "decision.json"
        self.decision.write_text(
            json.dumps(PREPARE_DECISION), encoding="utf-8"
        )

    def prepare(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return auto_release.main(
                [
                    "prepare",
                    "--decision",
                    str(self.decision),
                    "--date",
                    "2026-12-31",
                    "--repo-root",
                    str(self.root),
                ]
            )

    def test_prepare_rewrites_all_four_files(self):
        self.prepare()

        source = (self.root / "appector" / "__init__.py").read_text()
        self.assertIn('__version__ = "0.8.0"', source)

        changelog = (self.root / "CHANGELOG.md").read_text()
        section = changelog.split("## [0.7.0]")[0]
        self.assertIn("## [0.8.0] - 2026-12-31", section)
        self.assertIn("### Added", section)
        self.assertIn("- Add a widget (#21).", section)
        self.assertIn("### Changed", section)
        # The ampersand must survive as text, not break the file.
        self.assertIn("Rework the header & spacing (#22).", section)
        self.assertIn("### Fixed", section)
        self.assertIn("- Fix the list (#23).", section)
        self.assertIn("- Fix the crash on start (#24).", section)
        # The previous release keeps its own section below.
        self.assertIn("## [0.7.0] - 2026-12-30", changelog)

        security = (self.root / "SECURITY.md").read_text()
        self.assertIn("**v0.8.0**", security)
        self.assertNotIn("**v0.7.0**", security)

        metainfo = self.root / "assets" / "metainfo" / (
            "com.appector.appector.metainfo.xml"
        )
        # S314: the file is this test's own fixture, written by setUp,
        # not input from a request or a package.
        releases = ET.parse(metainfo).getroot().find("releases")  # noqa: S314
        first = releases.find("release")
        self.assertEqual(first.get("version"), "0.8.0")
        self.assertEqual(first.get("date"), "2026-12-31")
        items = first.find("description").findall("ul/li")
        self.assertEqual(len(items), 4)
        self.assertIn("Add a widget (#21).", items[0].text)
        # The old release is still there, below the new one.
        self.assertEqual(
            [r.get("version") for r in releases.findall("release")],
            ["0.8.0", "0.7.0"],
        )

    def test_the_prepared_changelog_renders_as_release_notes(self):
        self.prepare()
        changelog = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        notes, is_prerelease = release_notes.parse_changelog(changelog, "0.8.0")
        self.assertIsNotNone(notes)
        self.assertFalse(is_prerelease)
        self.assertIn("Add a widget (#21).", notes)
        self.assertNotIn("The previous feature", notes)

    def test_prepare_is_idempotent(self):
        self.prepare()
        before = {
            path: path.read_bytes()
            for path in (
                self.root / "appector" / "__init__.py",
                self.root / "CHANGELOG.md",
                self.root / "SECURITY.md",
                self.root
                / "assets"
                / "metainfo"
                / "com.appector.appector.metainfo.xml",
            )
        }
        self.prepare()
        for path, content in before.items():
            with self.subTest(path=path.name):
                self.assertEqual(path.read_bytes(), content)

    def test_prepare_refuses_a_decision_without_a_version(self):
        self.decision.write_text(
            json.dumps({"should_release": False, "version": None, "entries": []}),
            encoding="utf-8",
        )
        with self.assertRaises(SystemExit):
            self.prepare()

    def test_prepare_refuses_a_decision_without_entries(self):
        decision = dict(PREPARE_DECISION, entries=[])
        self.decision.write_text(json.dumps(decision), encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.prepare()

    def test_prepare_refuses_an_unparseable_date(self):
        with self.assertRaises(SystemExit):
            auto_release.main(
                [
                    "prepare",
                    "--decision",
                    str(self.decision),
                    "--date",
                    "31-12-2026",
                    "--repo-root",
                    str(self.root),
                ]
            )


class RecordTests(unittest.TestCase):
    def setUp(self):
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.root = Path(self._scratch.name)
        self.register = self.root / ".github" / "release-register.json"

    def record(self, number=1, title="Fix the dialog", labels="bug"):
        return run_main(
            [
                "record",
                "--number",
                str(number),
                "--title",
                title,
                "--labels",
                labels,
                "--merged-at",
                "2026-12-31T09:00:00Z",
                "--html-url",
                "https://example.test/1",
                "--register",
                str(self.register),
            ]
        )

    def test_record_appends_a_classified_entry(self):
        recorded = self.record()
        self.assertEqual(recorded["kind"], "fix")
        stored = json.loads(self.register.read_text(encoding="utf-8"))
        self.assertEqual(stored["schema"], 1)
        self.assertEqual(len(stored["entries"]), 1)
        self.assertEqual(stored["entries"][0]["number"], 1)
        self.assertEqual(stored["entries"][0]["labels"], ["bug"])

    def test_record_creates_the_register_when_missing(self):
        self.record()
        self.assertTrue(self.register.exists())

    def test_record_is_idempotent_per_pull_request(self):
        self.record()
        self.record()  # a re-run must not duplicate the entry
        stored = json.loads(self.register.read_text(encoding="utf-8"))
        self.assertEqual(len(stored["entries"]), 1)

    def test_record_rejects_a_malformed_timestamp(self):
        with self.assertRaises(SystemExit):
            run_main(
                [
                    "record",
                    "--number",
                    "2",
                    "--title",
                    "Fix",
                    "--merged-at",
                    "yesterday",
                    "--register",
                    str(self.register),
                ]
            )


class ClassifyCommandTests(unittest.TestCase):
    def test_classify_prints_the_kind(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            auto_release.main(["classify", "--title", "Fix the crash"])
        self.assertEqual(out.getvalue().strip(), "serious-fix")


if __name__ == "__main__":
    unittest.main()
