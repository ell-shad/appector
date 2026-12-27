"""Storage-health aggregation (§14 N-6).

Pure data, no GTK: every section is pinned with its own sources
stubbed, the ranking/parse/grouping logic runs for real, and the
collect entry is proven to keep every section when one source breaks.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from appector import storage_health
from appector.app_leftovers import Leftover
from appector.managers.flatpak import find_unused_refs
from appector.models import AppEntry


def _app(name, manager="APT", package_id=None, **kwargs):
    return AppEntry(
        name=name,
        manager=manager,
        source="local",
        package_id=package_id if package_id is not None else name.lower(),
        **kwargs,
    )


class BiggestTests(unittest.TestCase):
    def test_the_ranking_is_by_bytes_and_capped_by_limit(self):
        apps = [_app("Alpha"), _app("Beta"), _app("Gamma")]
        sizes = {
            "APT::alpha": 3000,
            "APT::beta": 1000,
            "APT::gamma": 2000,
        }
        with patch.object(storage_health, "measure_sizes", return_value=sizes):
            section = storage_health._biggest_section(apps, limit=2)

        self.assertEqual(section.state, "ok")
        self.assertEqual([row.title for row in section.rows], ["Alpha", "Gamma"])
        self.assertEqual(section.rows[0].meta, storage_health.format_bytes(3000))
        # N-11: the chart reads the number, not the formatted string.
        self.assertEqual(section.rows[0].size, 3000)
        self.assertEqual(section.rows[0].action, "details")
        self.assertIs(section.rows[0].target, apps[0])
        self.assertIn("3 app(s)", section.summary)

    def test_no_apps_is_empty_and_nothing_measured_is_unavailable(self):
        empty = storage_health._biggest_section([], limit=5)
        self.assertEqual(empty.state, "empty")

        apps = [_app("Ghost", manager="Flatpak", package_id="org.x.Ghost")]
        with patch.object(storage_health, "measure_sizes", return_value={}):
            section = storage_health._biggest_section(apps, limit=5)
        self.assertEqual(section.state, "unavailable")

    def test_the_apt_sizes_come_from_one_dpkg_query(self):
        apps = [_app("Firefox", package_id="firefox"), _app("Foo", package_id="libfoo")]
        run = patch(
            "appector.storage_health.subprocess.run",
            return_value=SimpleNamespace(
                returncode=0,
                stdout="firefox\t1024\nlibfoo\t2048\n",
                stderr="",
            ),
        )
        with run as subprocess_run:
            sizes = storage_health.measure_sizes(apps)

        self.assertEqual(sizes["APT::firefox"], 1024 * 1024)
        self.assertEqual(sizes["APT::libfoo"], 2048 * 1024)
        command = subprocess_run.call_args.args[0]
        self.assertEqual(command[:3], ["dpkg-query", "-W", "-f=${binary:Package}\t${Installed-Size}\n"])
        self.assertIn("firefox", command)
        self.assertIn("libfoo", command)
        self.assertEqual(subprocess_run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_flatpak_sizes_use_show_size_and_a_bare_byte_count(self):
        app = _app(
            "Editor",
            manager="Flatpak",
            package_id="org.example.Editor",
            installation="user",
        )
        with (
            patch("appector.storage_health.shutil.which", return_value="/usr/bin/flatpak"),
            patch(
                "appector.storage_health.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout="1073741824", stderr=""
                ),
            ) as subprocess_run,
        ):
            sizes = storage_health.measure_sizes([app])

        self.assertEqual(sizes["Flatpak::org.example.Editor"], 1073741824)
        command = subprocess_run.call_args.args[0]
        self.assertEqual(command[:3], ["flatpak", "info", "--show-size"])
        self.assertIn("--user", command)

    def test_a_missing_flatpak_binary_measures_nothing(self):
        app = _app(
            "Editor",
            manager="Flatpak",
            package_id="org.example.Editor",
        )
        with patch("appector.storage_health.shutil.which", return_value=None):
            sizes = storage_health.measure_sizes([app])
        self.assertEqual(sizes["Flatpak::org.example.Editor"], 0)

    def test_appimage_sizes_come_from_the_recorded_files(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "tool.AppImage"
            payload.write_bytes(b"x" * 100)
            app = _app("Tool", manager="AppImage", package_id=str(payload))
            app.removal_paths = [str(payload)]

            sizes = storage_health.measure_sizes([app])

        self.assertEqual(sizes[storage_health.app_key(app)], 100)


class LeftoversTests(unittest.TestCase):
    def test_rows_carry_the_settings_and_the_warnings(self):
        values = {"cleanup_keep_paths": ["/keep/me"], "cleanup_min_age_hours": 6}
        leftover = Leftover(
            path="/home/u/.config/gone",
            kind="config",
            name="gone",
            files=3,
            bytes=2048,
        )
        with patch(
            "appector.storage_health.find_leftovers",
            return_value=([leftover], ["over the cap"]),
        ) as find:
            section = storage_health._leftovers_section(values, None, limit=5)

        find.assert_called_once_with(
            keep=("/keep/me",), min_age_hours=6, now=None
        )
        self.assertEqual(section.state, "ok")
        self.assertEqual(section.rows[0].action, "leftovers")
        self.assertEqual(section.rows[0].meta, storage_health.format_bytes(2048))
        self.assertIn("1 folder(s)", section.summary)
        self.assertEqual(section.message, "over the cap")

    def test_no_leftovers_is_empty_with_the_warnings_as_the_message(self):
        with patch(
            "appector.storage_health.find_leftovers",
            return_value=([], ["nothing survived"]),
        ):
            section = storage_health._leftovers_section({}, None, limit=5)

        self.assertEqual(section.state, "empty")
        self.assertEqual(section.message, "nothing survived")


class FlatpakSectionTests(unittest.TestCase):
    def test_missing_flatpak_is_unavailable(self):
        with patch("appector.storage_health.shutil.which", return_value=None):
            section = storage_health._flatpak_section(limit=5)
        self.assertEqual(section.state, "unavailable")

    def test_a_successful_preview_lists_the_refs(self):
        preview = (
            "User installation:\n"
            "org.foo.Bar/x86_64/stable\n"
            "org.baz.Qux/aarch64/stable\n"
            "org.foo.Bar/x86_64/stable\n"
        )
        with (
            patch("appector.storage_health.shutil.which", return_value="/usr/bin/flatpak"),
            patch(
                "appector.storage_health.get_flatpak_unused_preview",
                return_value=(True, preview, ""),
            ),
        ):
            section = storage_health._flatpak_section(limit=5)

        self.assertEqual(section.state, "ok")
        self.assertEqual(len(section.rows), 2)  # deduped
        self.assertEqual(section.rows[0].action, "flatpak-unused")
        self.assertIn("2 runtime(s)", section.summary)

    def test_a_failed_check_is_an_error_section(self):
        with (
            patch("appector.storage_health.shutil.which", return_value="/usr/bin/flatpak"),
            patch(
                "appector.storage_health.get_flatpak_unused_preview",
                return_value=(False, "", "flatpak broke"),
            ),
        ):
            section = storage_health._flatpak_section(limit=5)

        self.assertEqual(section.state, "error")
        self.assertEqual(section.message, "flatpak broke")


class UnusedRefTests(unittest.TestCase):
    def test_refs_are_extracted_in_order_and_deduped(self):
        text = (
            "org.foo.Bar/x86_64/stable and org.baz.Qux/aarch64/stable, "
            "again org.foo.Bar/x86_64/stable"
        )
        self.assertEqual(
            find_unused_refs(text),
            ["org.foo.Bar/x86_64/stable", "org.baz.Qux/aarch64/stable"],
        )
        self.assertEqual(find_unused_refs(""), [])
        self.assertEqual(find_unused_refs(None), [])


class SnapSectionTests(unittest.TestCase):
    @staticmethod
    def _stdout():
        return (
            "Name    Version  Rev  Tracking       Publisher  Notes\n"
            "core22  1.0      100  latest/stable  canonical**  -\n"
            "core22  1.0      99   latest/stable  canonical**  disabled\n"
            "core22  1.0      98   latest/stable  canonical**  disabled\n"
            "foo     2.0      5    latest/stable  someone     -\n"
        )

    def test_missing_snap_is_unavailable(self):
        with patch("appector.storage_health.shutil.which", return_value=None):
            section = storage_health._snap_section(limit=5)
        self.assertEqual(section.state, "unavailable")

    def test_disabled_revisions_are_grouped_per_snap(self):
        with (
            patch("appector.storage_health.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.snap_revisions.shutil.which",
                  return_value="/usr/bin/snap"),
            patch(
                "appector.snap_revisions.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=self._stdout(), stderr=""
                ),
            ),
        ):
            section = storage_health._snap_section(limit=5)

        self.assertEqual(section.state, "ok")
        self.assertEqual(len(section.rows), 1)  # one row per snap
        self.assertEqual(section.rows[0].title, "core22")
        self.assertIn("99", section.rows[0].detail)
        self.assertIn("98", section.rows[0].detail)
        # N-10: the row opens the removal flow, it is no longer a dead end.
        self.assertEqual(section.rows[0].action, "snap-disabled")
        self.assertEqual(section.rows[0].target, "core22")
        self.assertIn("2 revision(s) across 1 snap(s)", section.summary)

    def test_a_failed_snap_list_is_an_error(self):
        with (
            patch("appector.storage_health.shutil.which", return_value="/usr/bin/snap"),
            patch("appector.snap_revisions.shutil.which",
                  return_value="/usr/bin/snap"),
            patch(
                "appector.snap_revisions.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1, stdout="", stderr="snapd is not running"
                ),
            ),
        ):
            section = storage_health._snap_section(limit=5)

        self.assertEqual(section.state, "error")
        self.assertEqual(section.message, "snapd is not running")


class DuplicatesTests(unittest.TestCase):
    def test_groups_merge_both_sides_of_the_collision(self):
        first = _app("Firefox", package_id="firefox")
        first.is_duplicate = True
        first.duplicate_with = ["Flatpak::org.mozilla.firefox"]
        second = _app(
            "Firefox", manager="Flatpak", package_id="org.mozilla.firefox"
        )
        second.is_duplicate = True
        second.duplicate_with = ["APT::firefox"]

        section = storage_health._duplicates_section(
            [first, second], limit=5
        )

        self.assertEqual(section.state, "ok")
        self.assertEqual(len(section.rows), 1)  # both sides, one group
        self.assertEqual(section.rows[0].meta, "2 installs")
        detail = section.rows[0].detail
        self.assertIn("APT::firefox", detail)
        self.assertIn("Flatpak::org.mozilla.firefox", detail)
        self.assertEqual(section.rows[0].action, "duplicates")

    def test_no_duplicates_is_empty(self):
        section = storage_health._duplicates_section(
            [_app("Solo")], limit=5
        )
        self.assertEqual(section.state, "empty")


class AutoremoveTests(unittest.TestCase):
    def test_success_lists_packages_with_the_freed_space(self):
        with patch(
            "appector.storage_health.get_apt_autoremove_preview",
            return_value=(True, ["orphan-a", "orphan-b"], "1.4 GB", "", None),
        ):
            section = storage_health._autoremove_section(limit=5)

        self.assertEqual(section.state, "ok")
        self.assertEqual(len(section.rows), 2)
        self.assertEqual(section.rows[0].action, "autoremove")
        self.assertEqual(section.summary, "2 package(s) · 1.4 GB")

    def test_no_packages_is_empty_and_failure_is_an_error(self):
        with patch(
            "appector.storage_health.get_apt_autoremove_preview",
            return_value=(True, [], "", "", None),
        ):
            empty = storage_health._autoremove_section(limit=5)
        self.assertEqual(empty.state, "empty")

        with patch(
            "appector.storage_health.get_apt_autoremove_preview",
            return_value=(False, [], "", "apt-get is gone", None),
        ):
            failed = storage_health._autoremove_section(limit=5)
        self.assertEqual(failed.state, "error")
        self.assertEqual(failed.message, "apt-get is gone")


class CollectTests(unittest.TestCase):
    _SECTIONS = (
        ("_biggest_section", "biggest"),
        ("_leftovers_section", "leftovers"),
        ("_flatpak_section", "flatpak-unused"),
        ("_snap_section", "snap-disabled"),
        ("_duplicates_section", "duplicates"),
        ("_autoremove_section", "autoremove"),
    )

    @classmethod
    def _stubs(cls, skip=()):
        """Fast stand-ins for every builder except the ones under test."""
        return {
            name: (
                lambda *args, _key=key, **kwargs: storage_health.HealthSection(
                    key=_key, title=_key
                )
            )
            for name, key in cls._SECTIONS
            if name not in skip
        }

    def test_sections_arrive_in_page_order(self):
        with patch.multiple(storage_health, **self._stubs()):
            sections = storage_health.collect([], values={})

        self.assertEqual(
            [section.key for section in sections],
            ["biggest", "leftovers", "flatpak-unused",
             "snap-disabled", "duplicates", "autoremove"],
        )

    def test_one_broken_source_yields_an_error_section_not_a_missing_one(self):
        with (
            patch.multiple(
                storage_health, **self._stubs(skip={"_flatpak_section"})
            ),
            patch(
                "appector.storage_health._flatpak_section",
                side_effect=RuntimeError("boom"),
            ),
        ):
            sections = storage_health.collect([], values={})

        self.assertEqual(len(sections), 6)
        broken = next(s for s in sections if s.key == "flatpak-unused")
        self.assertEqual(broken.state, "error")
        self.assertEqual(broken.message, "boom")
        # The neighbours still arrived.
        self.assertEqual(sections[0].key, "biggest")
        self.assertEqual(sections[-1].key, "autoremove")

    def test_values_default_to_the_live_settings(self):
        values = {"cleanup_keep_paths": ["/keep"], "cleanup_min_age_hours": 9}
        with (
            patch.multiple(
                storage_health, **self._stubs(skip={"_leftovers_section"})
            ),
            patch(
                "appector.storage_health.settings.current",
                return_value=values,
            ),
            patch(
                "appector.storage_health.find_leftovers",
                return_value=([], []),
            ) as find,
        ):
            storage_health.collect([])

        find.assert_called_once_with(
            keep=("/keep",), min_age_hours=9, now=None
        )


if __name__ == "__main__":
    unittest.main()
