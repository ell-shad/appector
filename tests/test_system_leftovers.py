"""System-scope leftovers (roadmap §14 N-9; §13.7 Phase 4).

Three layers, one per class:

* the catalogue shape — ``is_candidate_path`` is the whole allow-list
  that keeps a request from ever naming an arbitrary path;
* the scan — roots, registries, keep list and measuring with the shared
  walker, with the invoking user's own home skipped;
* the root helper — request validation (plan binding, shape gate) and
  the two handlers, whose re-measure refuses anything the preview would
  not have offered.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from appector import app_leftovers, cleanup, plans, system_leftovers
from appector import helper
from appector.helper import RequestError
from appector.plans import Plan


class CandidatePathTests(unittest.TestCase):
    """The shape gate: a direct child of a catalogue parent, nothing else."""

    def test_catalogue_shapes_are_accepted(self):
        accepted = [
            "/var/lib/flatpak/app/org.mozilla.firefox",
            "/var/snap/firefox",
            "/home/u/.config/firefox",
            "/home/u/.cache/firefox",
            "/home/u/snap/firefox",
            "/home/u/.var/app/org.mozilla.firefox",
            "/home/u/.local/share/flatpak",
        ]
        for path in accepted:
            with self.subTest(path=path):
                self.assertTrue(system_leftovers.is_candidate_path(path))

    def test_foreign_shallow_and_traversal_paths_are_rejected(self):
        rejected = [
            "/etc/passwd",
            "/var/lib/flatpak",
            "/var/lib/flatpak/app/a/b",  # deeper than one child
            "/var/snap/firefox/current",  # depth
            "/home/u/.config/../x",  # traversal
            "/home/u/.config/firefox/sub",  # depth inside a home
            "/home/u/.local/x",  # only the two known deep parents
            "/root/.config/firefox",  # not /home
            "home/u/.config/firefox",  # relative
            "/home/u/.config/firefox/",  # not normalised
            "",
            None,
        ]
        for path in rejected:
            with self.subTest(path=path):
                self.assertFalse(system_leftovers.is_candidate_path(path))

    def test_a_hostile_component_is_rejected(self):
        for name in ("..", "a b", "a\nb", "."):
            path = f"/var/snap/{name}"
            with self.subTest(path=path):
                self.assertFalse(system_leftovers.is_candidate_path(path))


def _plan_payload(plan):
    return {
        "action": plan.action,
        "package_ids": plan.package_ids,
        "removed_preview": plan.removed_preview,
        "text": plan.text,
        "plan_hash": plan.plan_hash,
        "effects": plan.effects,
    }


def _clean_request(paths, plan=None):
    """A well-formed clean-leftovers-system request for *paths*."""
    if plan is None:
        plan = Plan(
            action="cleanup-leftovers",
            package_ids=list(paths),
            removed_preview=["files:1", "bytes:1"],
        )
    return {
        "version": 1,
        "action": "clean-leftovers-system",
        "nonce": "a" * 32,
        "packages": list(paths),
        "plan": _plan_payload(plan),
        "plan_hash": plan.plan_hash,
    }


class ScanTests(unittest.TestCase):
    """Measuring every catalogue root, with the invoking home skipped."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)

        # The catalogue constants are globals, so pointing them at a temp
        # tree exercises the real code paths without needing root.
        self.home_root = root / "home"
        self.flatpak_root = root / "var" / "lib" / "flatpak" / "app"
        self.snap_root = root / "var" / "snap"
        for directory in (self.flatpak_root, self.snap_root):
            directory.mkdir(parents=True)

        self.home_patch = mock.patch.object(
            system_leftovers, "HOME_ROOT", str(self.home_root)
        )
        self.flatpak_patch = mock.patch.object(
            system_leftovers, "FLATPAK_APP_ROOT", str(self.flatpak_root)
        )
        self.snap_patch = mock.patch.object(
            system_leftovers, "SNAP_ROOT", str(self.snap_root)
        )
        self.env_patch = mock.patch.dict(
            os.environ, {"HOME": str(self.home_root / "me")}
        )
        for patcher in (
            self.home_patch,
            self.flatpak_patch,
            self.snap_patch,
            self.env_patch,
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        # The three registries the evidence rests on; the real _registries()
        # runs against these, so its warnings are exercised too. Each
        # patcher's mock is kept so a test can change what is "installed".
        registry_targets = {
            "dpkg_states": ("_dpkg_package_states", (set(), set())),
            "flatpak_ids": ("_flatpak_installed_ids", set()),
            "snap_names": ("_snap_installed_names", set()),
        }
        for attribute, (target, value) in registry_targets.items():
            patcher = mock.patch.object(
                app_leftovers, target, return_value=value
            )
            setattr(self, attribute, patcher.start())
            self.addCleanup(patcher.stop)

    def _folder(self, *parts, files=1):
        path = Path(*parts)
        path.mkdir(parents=True, exist_ok=True)
        for index in range(files):
            (path / f"f{index}").write_bytes(b"x" * 10)
        return path

    def test_uninstalled_app_folders_outside_homes_are_measured(self):
        self.flatpak_ids.return_value = {"org.mozilla.firefox"}
        self.snap_names.return_value = {"firefox"}
        self._folder(self.flatpak_root, "org.gone.App", files=2)
        self._folder(self.flatpak_root, "org.mozilla.firefox")  # installed
        self._folder(self.snap_root, "gone-snap", files=3)
        self._folder(self.snap_root, "firefox")  # installed

        leftovers, warnings = system_leftovers.scan()

        paths = {item.path for item in leftovers}
        self.assertIn(str(self.flatpak_root / "org.gone.App"), paths)
        self.assertIn(str(self.snap_root / "gone-snap"), paths)
        self.assertEqual(warnings, [])
        by_path = {item.path: item for item in leftovers}
        self.assertEqual(by_path[str(self.snap_root / "gone-snap")].files, 3)

    def test_other_users_folders_are_scanned_and_this_home_is_skipped(self):
        self.dpkg_states.return_value = (set(), {"firefox"})
        self.flatpak_ids.return_value = {"org.mozilla.firefox"}
        self.snap_names.return_value = {"firefox"}
        me = self.home_root / "me"
        other = self.home_root / "other"
        self._folder(me / ".config" / "firefox")  # this user's own home
        self._folder(other / ".var" / "app" / "org.gone.App", files=2)
        self._folder(other / "snap" / "gone-snap")
        self._folder(other / ".config" / "firefox")  # removed package
        self._folder(other / ".config" / "keepsake")  # not in any registry

        leftovers, _warnings = system_leftovers.scan()

        paths = {item.path for item in leftovers}
        self.assertNotIn(str(me / ".config" / "firefox"), paths)
        self.assertIn(str(other / ".var" / "app" / "org.gone.App"), paths)
        self.assertIn(str(other / "snap" / "gone-snap"), paths)
        self.assertIn(str(other / ".config" / "firefox"), paths)
        # A folder whose name matches no removed record is never offered.
        self.assertNotIn(str(other / ".config" / "keepsake"), paths)

    def test_a_registry_that_cannot_be_read_closes_its_family(self):
        self._folder(self.flatpak_root, "org.gone.App")
        self._folder(self.snap_root, "gone-snap")
        self.flatpak_ids.return_value = None
        self.snap_names.return_value = None

        leftovers, warnings = system_leftovers.scan()

        # Fail closed: no ids means nothing can be proven gone, so neither
        # family is offered — and the user is told why.
        self.assertEqual(leftovers, [])
        self.assertTrue(any("Flatpak" in note for note in warnings))
        self.assertTrue(any("Snap" in note for note in warnings))

    def test_an_unreadable_package_database_is_a_warning_not_a_crash(self):
        self.dpkg_states.side_effect = OSError("status is locked")
        self._folder(self.flatpak_root, "org.gone.App")

        leftovers, warnings = system_leftovers.scan()

        # The other families still work; only the package folders rest
        # on the database that could not be read.
        self.assertEqual(len(leftovers), 1)
        self.assertTrue(
            any("Package folders could not be checked" in note
                for note in warnings)
        )

    def test_the_keep_list_is_applied_and_filtered_out(self):
        gone = self._folder(self.snap_root, "gone-snap")
        kept = self._folder(self.flatpak_root, "org.gone.App")

        leftovers, _warnings = system_leftovers.scan(
            keep=(str(kept),)
        )
        paths = {item.path for item in leftovers}
        self.assertIn(str(gone), paths)
        self.assertNotIn(str(kept), paths)

        # filter_kept is the same rule applied to an already-measured
        # list (what the helper's rows become).
        selected = [
            app_leftovers.Leftover(
                path=str(kept), kind="snap", name="x", files=1, bytes=1
            ),
            app_leftovers.Leftover(
                path=str(gone), kind="snap", name="y", files=1, bytes=1
            ),
        ]
        filtered = system_leftovers.filter_kept(selected, (str(kept),))
        self.assertEqual([item.path for item in filtered], [str(gone)])
        # Without a keep list nothing is filtered.
        self.assertEqual(system_leftovers.filter_kept(selected, ()), selected)


class PlanTests(unittest.TestCase):
    def _leftovers(self):
        return [
            app_leftovers.Leftover(
                path="/var/snap/a", kind="snap", name="a",
                files=2, bytes=20,
            ),
            app_leftovers.Leftover(
                path="/var/snap/b", kind="snap", name="b",
                files=3, bytes=30,
            ),
        ]

    def test_the_plan_binds_the_paths_and_the_amounts(self):
        plan = system_leftovers.build_plan(self._leftovers())

        self.assertEqual(plan.action, "cleanup-leftovers")
        self.assertEqual(plan.package_ids, ["/var/snap/a", "/var/snap/b"])
        self.assertEqual(plan.removed_preview, ["files:5", "bytes:50"])
        self.assertIn("2 leftover folders", plan.text)
        self.assertIn(cleanup.format_bytes(50), plan.text)

    def test_the_gate_accepts_the_confirmed_selection(self):
        selected = self._leftovers()
        plan = system_leftovers.build_plan(selected)

        ok, message = plans.check_leftover_plan(
            plan, [item.path for item in selected], 5, 50
        )
        self.assertTrue(ok, message)

    def test_the_gate_refuses_a_missing_or_foreign_plan(self):
        selected = [item.path for item in self._leftovers()]

        ok, message = plans.check_leftover_plan(None, selected, 1, 1)
        self.assertFalse(ok)
        self.assertIn("plan", message.lower())

        foreign = Plan(action="cleanup", package_ids=["apt-cache"],
                       removed_preview=["files:1", "bytes:1"])
        ok, message = plans.check_leftover_plan(foreign, selected, 1, 1)
        self.assertFalse(ok)
        self.assertIn("leftover", message)

    def test_the_gate_refuses_a_set_that_does_not_match(self):
        plan = system_leftovers.build_plan(self._leftovers())

        ok, message = plans.check_leftover_plan(
            plan, ["/var/snap/a"], 2, 20
        )
        self.assertFalse(ok)
        self.assertIn("does not match", message)

    def test_the_gate_refuses_growth_but_accepts_shrink(self):
        plan = system_leftovers.build_plan(self._leftovers())
        paths = [item.path for item in self._leftovers()]

        ok, message = plans.check_leftover_plan(plan, paths, 5, 51)
        self.assertFalse(ok)
        self.assertIn("changed", message)

        ok, message = plans.check_leftover_plan(plan, paths, 4, 40)
        self.assertTrue(ok, message)


class HelperValidationTests(unittest.TestCase):
    def test_a_well_formed_request_is_accepted(self):
        normalized = helper.validate_request(
            _clean_request(["/var/snap/gone"])
        )

        self.assertEqual(normalized["action"], "clean-leftovers-system")
        self.assertEqual(normalized["packages"], ["/var/snap/gone"])
        self.assertEqual(normalized["plan"].action, "cleanup-leftovers")

    def test_the_shape_gate_rejects_anything_outside_the_catalogue(self):
        for path in ("/etc/passwd", "/var/snap/a/b", "/home/u/.config/../x"):
            with self.subTest(path=path):
                with self.assertRaises(RequestError) as caught:
                    helper.validate_request(_clean_request([path]))
                self.assertIn("leftover folder", str(caught.exception))

    def test_a_plan_is_required(self):
        request = _clean_request(["/var/snap/gone"])
        del request["plan"]
        del request["plan_hash"]

        with self.assertRaises(RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("plan", str(caught.exception).lower())

    def test_a_plan_naming_another_set_is_rejected(self):
        plan = Plan(
            action="cleanup-leftovers",
            package_ids=["/var/snap/other"],
            removed_preview=["files:1", "bytes:1"],
        )
        request = _clean_request(["/var/snap/gone"], plan=plan)

        with self.assertRaises(RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("does not match", str(caught.exception))

    def test_a_plan_for_a_different_action_is_rejected(self):
        plan = Plan(
            action="cleanup",
            package_ids=["/var/snap/gone"],
            removed_preview=["files:1", "bytes:1"],
        )
        request = _clean_request(["/var/snap/gone"], plan=plan)

        with self.assertRaises(RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("leftover cleanup", str(caught.exception))


class _Stream:
    """The helper's event sink, recording what a handler emits."""

    def __init__(self):
        self.events = []

    def emit(self, event_type, **fields):
        self.events.append((event_type, fields))


class HandlerTests(unittest.TestCase):
    def _leftovers(self, *paths):
        return [
            app_leftovers.Leftover(
                path=path, kind="snap", name=path.rsplit("/", 1)[-1],
                files=1, bytes=10,
            )
            for path in paths
        ]

    def test_the_list_handler_reports_the_scan_as_rows(self):
        stream = _Stream()
        rows = [
            {"path": "/var/snap/gone", "kind": "snap", "name": "gone",
             "files": 1, "bytes": 10}
        ]

        with mock.patch.object(
            system_leftovers,
            "scan",
            return_value=(
                self._leftovers("/var/snap/gone"),
                ["a note"],
            ),
        ):
            result = helper.handle_list_leftovers_system({}, stream)

        self.assertTrue(result["ok"])
        event_type, fields = stream.events[0]
        self.assertEqual(event_type, "leftovers")
        self.assertEqual(fields["rows"], rows)
        self.assertEqual(fields["warnings"], ["a note"])

    def test_the_delete_handler_removes_exactly_the_confirmed_set(self):
        measured = self._leftovers("/var/snap/a", "/var/snap/b")
        # The plan is built from the same measurement the confirmation
        # showed, as the flow does on screen.
        plan = system_leftovers.build_plan(measured)
        request = helper.validate_request(
            _clean_request(["/var/snap/a", "/var/snap/b"], plan=plan)
        )
        stream = _Stream()
        removed = []

        def fake_clean(leftover, **_kwargs):
            removed.append(leftover.path)
            return True, leftover.files, leftover.bytes, ""

        with mock.patch.object(
            system_leftovers,
            "scan",
            return_value=(
                self._leftovers("/var/snap/a", "/var/snap/b", "/var/snap/c"),
                [],
            ),
        ), mock.patch.object(
            app_leftovers, "clean", side_effect=fake_clean
        ):
            result = helper.handle_clean_leftovers_system(request, stream)

        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(removed, ["/var/snap/a", "/var/snap/b"])
        self.assertIn("2 folder(s)", result["message"])

    def test_a_folder_that_is_no_longer_offerable_refuses_first(self):
        request = helper.validate_request(_clean_request(["/var/snap/a"]))
        stream = _Stream()

        with mock.patch.object(
            system_leftovers, "scan", return_value=(self._leftovers(), [])
        ), mock.patch.object(
            app_leftovers, "clean"
        ) as clean:
            result = helper.handle_clean_leftovers_system(request, stream)

        self.assertFalse(result["ok"])
        self.assertIn("no longer leftovers", result["message"])
        clean.assert_not_called()

    def test_growth_since_the_preview_refuses_before_any_deletion(self):
        # The plan the user confirmed is smaller than what a fresh scan
        # measures right now — the folder grew after the confirm.
        plan = Plan(
            action="cleanup-leftovers",
            package_ids=["/var/snap/a"],
            removed_preview=["files:1", "bytes:10"],
        )
        request = helper.validate_request(_clean_request(["/var/snap/a"], plan))
        grown = [
            app_leftovers.Leftover(
                path="/var/snap/a", kind="snap", name="a",
                files=99, bytes=999,
            )
        ]
        stream = _Stream()

        with mock.patch.object(
            system_leftovers, "scan", return_value=(grown, [])
        ), mock.patch.object(
            app_leftovers, "clean"
        ) as clean:
            result = helper.handle_clean_leftovers_system(request, stream)

        self.assertFalse(result["ok"])
        self.assertIn("changed", result["message"])
        clean.assert_not_called()


if __name__ == "__main__":
    unittest.main()
