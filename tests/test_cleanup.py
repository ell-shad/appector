"""Roadmap §13.3-§13.4: the cleanup foundation and the package cleaners.

Three layers, in the order the roadmap builds them:

* the **catalogue** — static, built-in rules with no user-supplied input;
* the **walk** — descriptor-anchored preview/deletion with the safety
  defaults (roots preserved, owner/age/kind filters, keep list, caps,
  no symlink following, no mount crossing);
* the **helper action** — `clean-apt` names a rule id, re-measures
  root-side, and is bound to the plan the user confirmed.

Everything runs without root and without a display: the walk uses temp
directories, and the handler is exercised with its subprocess faked.
"""

import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from appector import cleanup, cleanup_rules, helper
from appector.cleanup_rules import CleanerRule
from appector.plans import Plan, check_cleanup_plan, plan_stats


def _walk_rule(root, **overrides):
    """A user-scoped walk rule rooted at a temp directory."""
    values = {
        "rule_id": "test-walk",
        "title": "Test walk",
        "scope": "user",
        "kind": "walk",
        "roots": (root,),
        "owner": "any",
        "min_age_seconds": 0,
    }
    values.update(overrides)
    return CleanerRule(**values)


class CatalogueTests(unittest.TestCase):
    def test_the_catalogue_is_structurally_sound(self):
        # The catalogue is code, so this is a bug check rather than a
        # security check — but every invariant the walker relies on is
        # asserted here once, centrally.
        self.assertEqual(cleanup_rules.validate_catalogue(), [])

    def test_lookup_never_raises_on_input(self):
        self.assertIsNone(cleanup_rules.get_rule(None))
        self.assertIsNone(cleanup_rules.get_rule("../etc/passwd"))
        self.assertIsNone(cleanup_rules.get_rule(42))
        self.assertEqual(
            cleanup_rules.get_rule("apt-cache").kind, "command"
        )

    def test_only_system_rules_may_require_root(self):
        for rule in cleanup_rules.RULES.values():
            if rule.requires_root:
                self.assertEqual(rule.scope, "system", rule.rule_id)

    def test_roots_resolve_per_user_and_unresolved_roots_are_dropped(self):
        trash = cleanup_rules.RULES["user-trash"]
        env = {"HOME": "/home/tester", "XDG_DATA_HOME": "/home/tester/.local/share"}
        self.assertEqual(
            cleanup.resolve_roots(trash, env),
            [
                "/home/tester/.local/share/Trash/files",
                "/home/tester/.local/share/Trash/info",
            ],
        )

        broken = _walk_rule("/tmp", roots=("{nope}/x", "/tmp/real"))
        self.assertEqual(cleanup.resolve_roots(broken, {}), ["/tmp/real"])

    def test_a_setting_can_only_tighten_the_age_cutoff(self):
        rule = cleanup_rules.RULES["user-tmp"]
        self.assertEqual(rule.min_age_seconds, 6 * 3600)

        tightened = cleanup.apply_overrides(rule, min_age_hours=48)
        self.assertEqual(tightened.min_age_seconds, 48 * 3600)

        loosened = cleanup.apply_overrides(rule, min_age_hours=1)
        self.assertEqual(loosened.min_age_seconds, rule.min_age_seconds)

        untouched = cleanup.apply_overrides(rule, min_age_hours=0)
        self.assertEqual(untouched.min_age_seconds, rule.min_age_seconds)


class WalkTests(unittest.TestCase):
    """The descriptor-anchored walk, on trees we build ourselves."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "root"
        (self.root / "sub" / "deep").mkdir(parents=True)

        self.old = time.time() - 48 * 3600
        self._write("fresh.txt", "fresh")
        self._write("stale.txt", "x" * 100, age=self.old)
        self._write("sub/nested.txt", "y" * 10, age=self.old)
        self._write("sub/deep/deep.txt", "z" * 5, age=self.old)
        self._write("excluded.log", "no", age=self.old)

    def _write(self, relative, content, age=None):
        path = self.root / relative
        path.write_text(content, encoding="utf-8")
        if age is not None:
            os.utime(path, (age, age))
        return path

    def test_preview_counts_only_candidates_and_never_modifies(self):
        rule = _walk_rule(
            str(self.root),
            min_age_seconds=3600,
            exclude_names=("excluded.log",),
        )

        preview = cleanup.preview_walk(rule)

        # stale.txt + nested + deep: fresh.txt is too young, the .log is
        # excluded, and no directory is ever a candidate.
        self.assertEqual(preview.files, 3)
        self.assertEqual(preview.bytes, 115)
        self.assertTrue((self.root / "stale.txt").exists())
        self.assertTrue((self.root / "fresh.txt").exists())
        self.assertFalse(preview.capped)

    def test_delete_walk_removes_contents_but_never_the_roots(self):
        rule = _walk_rule(str(self.root))

        deleted = cleanup.delete_walk(rule)

        self.assertEqual(deleted.files, 5)
        # The root and its directories survive (BleachBit #2123).
        self.assertTrue(self.root.is_dir())
        self.assertTrue((self.root / "sub").is_dir())
        self.assertTrue((self.root / "sub" / "deep").is_dir())
        # Every file is gone; only the directories remain.
        self.assertEqual(list(self.root.iterdir()), [self.root / "sub"])

    def test_a_symlink_is_never_followed_and_never_deleted(self):
        target = Path(tempfile.mkdtemp())
        self.addCleanup(
            lambda: __import__("shutil").rmtree(target, ignore_errors=True)
        )
        (target / "keepme").write_text("precious", encoding="utf-8")
        link = self.root / "link"
        os.symlink(target, link)

        cleanup.delete_walk(_walk_rule(str(self.root)))

        self.assertTrue(link.is_symlink(), "the link itself must survive")
        self.assertTrue((target / "keepme").exists(), "the target must survive")

    def test_special_files_are_skipped(self):
        fifo = self.root / "pipe"
        os.mkfifo(fifo)

        preview = cleanup.preview_walk(_walk_rule(str(self.root)))

        self.assertTrue(fifo.exists())
        # Every file counts as a candidate; the fifo is counted as
        # skipped, never as something to delete.
        self.assertEqual(preview.files, 5)
        self.assertGreaterEqual(preview.skipped, 1)

    def test_the_owner_filter_keeps_other_users_files(self):
        if os.getuid() == 0:
            self.skipTest("running as root: every fixture file is root-owned")

        preview = cleanup.preview_walk(_walk_rule(str(self.root), owner="root"))

        # Nothing here is owned by root, so a root-scoped rule previews
        # empty rather than deleting blindly.
        self.assertEqual(preview.files, 0)

        own = cleanup.preview_walk(_walk_rule(str(self.root), owner="self"))
        self.assertEqual(own.files, 5)

    def test_the_keep_list_is_preserved(self):
        kept = str(self.root / "stale.txt")

        deleted = cleanup.delete_walk(
            _walk_rule(str(self.root)), keep=[kept, "/elsewhere/ignored"]
        )

        self.assertEqual(deleted.files, 4)
        self.assertTrue((self.root / "stale.txt").exists())

    def test_a_cap_stops_the_preview_and_blocks_the_deletion(self):
        rule = _walk_rule(str(self.root), max_files=2)

        preview = cleanup.preview_walk(rule)
        self.assertTrue(preview.capped)
        self.assertEqual(preview.files, 2)

        deleted = cleanup.delete_walk(rule)
        # A capped preview must never be half-applied: nothing goes.
        self.assertTrue(deleted.capped)
        self.assertEqual(deleted.files, 0)
        self.assertTrue((self.root / "stale.txt").exists())

    def test_a_file_replaced_between_the_passes_survives(self):
        rule = _walk_rule(str(self.root))
        preview = cleanup.preview_walk(rule)
        self.assertEqual(preview.files, 5)

        original_walk = cleanup._walk
        passes = {"count": 0}

        def racing_walk(root, context, visit):
            passes["count"] += 1
            if passes["count"] == 2:
                # Exactly between the collecting pass and the destructive
                # one, a target is swapped for a different file whose
                # inode cannot be the previewed one.
                replacement = self.root / "replacement.tmp"
                replacement.write_text("someone else's data", encoding="utf-8")
                victim = self.root / "stale.txt"
                victim.unlink()
                replacement.rename(victim)
            return original_walk(root, context, visit)

        with patch.object(cleanup, "_walk", side_effect=racing_walk):
            deleted = cleanup.delete_walk(rule)

        self.assertTrue(
            (self.root / "stale.txt").exists(),
            "the swapped file must survive the identity check",
        )
        self.assertEqual(deleted.files, 4)

    def test_an_unreadable_root_is_reported_not_raised(self):
        rule = _walk_rule(str(self.root / "does-not-exist"))

        preview = cleanup.preview_walk(rule)

        self.assertEqual(preview.files, 0)
        self.assertEqual(preview.errors, 1)


class PlanTests(unittest.TestCase):
    def _preview(self, files=3, size=120):
        return cleanup.RulePreview(rule_id="apt-cache", files=files, bytes=size)

    def test_plan_stats_reads_the_previewed_amounts(self):
        plan = cleanup.build_plan(
            cleanup_rules.RULES["apt-cache"], self._preview()
        )

        self.assertEqual(plan.action, "cleanup")
        self.assertEqual(plan.package_ids, ["apt-cache"])
        self.assertEqual(plan_stats(plan), (3, 120))

    def test_plan_stats_ignores_malformed_tokens(self):
        plan = Plan(
            action="cleanup",
            package_ids=["apt-cache"],
            removed_preview=["files:7", "bytes:9", "junk", "bytes:na", "files:-4"],
        )
        # Junk and negative amounts are dropped; the last valid token of
        # each kind wins.
        self.assertEqual(plan_stats(plan), (7, 9))

    def test_the_gate_refuses_a_missing_or_mismatched_plan(self):
        self.assertFalse(check_cleanup_plan(None, "apt-cache", 0, 0)[0])
        self.assertFalse(
            check_cleanup_plan(
                Plan(action="remove", package_ids=["apt-cache"]),
                "apt-cache",
                1,
                1,
            )[0]
        )
        self.assertFalse(
            check_cleanup_plan(
                cleanup.build_plan(
                    cleanup_rules.RULES["apt-cache"], self._preview()
                ),
                "apt-lists",
                1,
                1,
            )[0]
        )

    def test_the_gate_refuses_when_the_target_grew(self):
        plan = cleanup.build_plan(
            cleanup_rules.RULES["apt-cache"], self._preview()
        )

        ok_more_files, _ = check_cleanup_plan(plan, "apt-cache", 4, 100)
        ok_more_bytes, _ = check_cleanup_plan(plan, "apt-cache", 1, 5000)
        ok_smaller, _ = check_cleanup_plan(plan, "apt-cache", 1, 10)

        self.assertFalse(ok_more_files)
        self.assertFalse(ok_more_bytes)
        self.assertTrue(ok_smaller)


class MeasurementTests(unittest.TestCase):
    def test_measure_archives_counts_only_top_level_debs(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "a_1.0_amd64.deb").write_bytes(b"x" * 10)
            Path(directory, "b_1.0_all.deb").write_bytes(b"y" * 5)
            Path(directory, "notes.txt").write_text("ignored", encoding="utf-8")
            partial = Path(directory, "partial")
            partial.mkdir()
            (partial / "c_1.0_amd64.deb").write_bytes(b"z" * 100)

            files, size = cleanup.measure_archives(directory)

        self.assertEqual((files, size), (2, 15))

    def test_measure_autoclean_ignores_versions_a_source_still_offers(self):
        policy = (
            "keepme:\n"
            "  Installed: 1.0\n"
            "  Candidate: 1.0\n"
            "  Version table:\n"
            "     1.0 500\n"
            "        500 http://example/debian stable/main amd64 Packages\n"
            "\n"
            "gone:\n"
            "  Installed: 2.0\n"
            "  Candidate: 2.1\n"
            "  Version table:\n"
            "     2.1 500\n"
            "        500 http://example/debian stable/main amd64 Packages\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "keepme_1.0_amd64.deb").write_bytes(b"x" * 10)
            Path(directory, "gone_2.0_amd64.deb").write_bytes(b"y" * 40)

            completed = Mock(returncode=0, stdout=policy)
            with patch("subprocess.run", return_value=completed) as run:
                files, size = cleanup.measure_autoclean(directory)

        self.assertEqual((files, size), (1, 40))
        self.assertIn("apt-cache", run.call_args.args[0])

    def test_measure_autoclean_falls_back_to_the_whole_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "a_1.0_amd64.deb").write_bytes(b"x" * 10)
            Path(directory, "b_1.0_amd64.deb").write_bytes(b"y" * 5)

            with patch(
                "subprocess.run",
                side_effect=OSError("no apt-cache"),
            ):
                files, size = cleanup.measure_autoclean(directory)

        self.assertEqual((files, size), (2, 15))


def _plan_payload(plan):
    return {
        "action": plan.action,
        "package_ids": plan.package_ids,
        "removed_preview": plan.removed_preview,
        "text": plan.text,
        "plan_hash": plan.plan_hash,
        "effects": plan.effects,
    }


def _clean_request(rule_id, plan=None, rule=None):
    """A well-formed clean-apt request for *rule_id*."""
    rule = rule or cleanup_rules.get_rule(rule_id)
    if plan is None:
        preview = cleanup.RulePreview(
            rule_id=rule_id, files=1, bytes=10
        )
        plan = cleanup.build_plan(rule, preview)
    return {
        "version": 1,
        "action": "clean-apt",
        "nonce": "a" * 32,
        "packages": [rule_id],
        "plan": _plan_payload(plan),
        "plan_hash": plan.plan_hash,
    }


class HelperValidationTests(unittest.TestCase):
    def test_a_well_formed_request_is_accepted(self):
        normalized = helper.validate_request(_clean_request("apt-cache"))

        self.assertEqual(normalized["action"], "clean-apt")
        self.assertEqual(normalized["packages"], ["apt-cache"])
        self.assertEqual(normalized["plan"].action, "cleanup")

    def test_an_unknown_cleaner_is_rejected(self):
        request = _clean_request("apt-cache")
        request["packages"] = ["../../etc"]

        with self.assertRaises(helper.RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("Unknown cleaner", str(caught.exception))

    def test_a_user_scoped_rule_never_reaches_the_helper(self):
        request = _clean_request("apt-cache")
        user_plan = Plan(
            action="cleanup",
            package_ids=["user-trash"],
            removed_preview=["files:1", "bytes:1"],
        )
        request["packages"] = ["user-trash"]
        request["plan"] = _plan_payload(user_plan)
        request["plan_hash"] = user_plan.plan_hash

        with self.assertRaises(helper.RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("system cleaner", str(caught.exception))

    def test_a_rule_outside_the_catalogue_is_rejected(self):
        request = _clean_request("apt-cache")
        rule = CleanerRule(
            rule_id="no-root",
            title="No root",
            scope="system",
            kind="command",
            command=("true",),
            requires_root=False,
        )
        plan = cleanup.build_plan(
            rule, cleanup.RulePreview(rule_id="no-root", files=1, bytes=1)
        )
        request["packages"] = ["no-root"]
        request["plan"] = _plan_payload(plan)
        request["plan_hash"] = plan.plan_hash

        # Not in the compiled catalogue, so it never even gets as far as
        # the requires-root check.
        with self.assertRaises(helper.RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("Unknown cleaner", str(caught.exception))

    def test_a_plan_for_a_different_action_is_rejected(self):
        request = _clean_request("apt-cache")
        wrong = Plan(
            action="remove",
            package_ids=["apt-cache"],
            removed_preview=[],
        )
        request["plan"] = _plan_payload(wrong)
        request["plan_hash"] = wrong.plan_hash

        with self.assertRaises(helper.RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("does not match a cleanup", str(caught.exception))

    def test_a_plan_naming_another_rule_is_rejected(self):
        request = _clean_request("apt-cache")
        other = Plan(
            action="cleanup",
            package_ids=["apt-lists"],
            removed_preview=["files:1", "bytes:1"],
        )
        request["plan"] = _plan_payload(other)
        request["plan_hash"] = other.plan_hash

        with self.assertRaises(helper.RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("does not match the requested cleaner", str(caught.exception))

    def test_a_tampered_plan_hash_is_rejected(self):
        request = _clean_request("apt-cache")
        request["plan_hash"] = "b" * 64

        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)

    def test_more_than_one_rule_is_rejected(self):
        request = _clean_request("apt-cache")
        request["packages"] = ["apt-cache", "apt-lists"]

        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)

    def test_the_action_must_match_the_authorized_one(self):
        request = _clean_request("apt-cache")

        result = helper.process_request(request, authorized_action="remove-apt")

        self.assertFalse(result["ok"])
        self.assertIn("does not match", result["message"])


class HelperHandlerTests(unittest.TestCase):
    """The root-side handler, with its subprocess and walker faked."""

    @staticmethod
    def _stream():
        stream = Mock()
        stream.cancel = None
        stream.cancelled = False
        return stream

    def _run(self, request, preview=None):
        """Run one request with the root-side measurement under our control.

        The plan in these tests claims 1 file / 10 bytes, so the handler's
        own re-measurement has to agree with it — otherwise the growth
        gate (correctly) refuses before any handler logic runs.
        """
        if preview is None:
            preview = cleanup.RulePreview(
                rule_id=request["packages"][0], files=1, bytes=10
            )
        with patch.object(
            helper.cleanup, "system_rule_preview", return_value=preview
        ):
            return helper.process_request(request, stream=self._stream())

    def test_a_command_rule_runs_the_declared_command(self):
        request = _clean_request("apt-cache")
        completed = Mock(success=True, returncode=0, output="")

        with patch.object(helper, "_run_streaming", return_value=completed) as run:
            result = self._run(request)

        self.assertTrue(result["ok"])
        command = run.call_args.args[1]
        self.assertEqual(os.path.basename(command[0]), "apt-get")
        self.assertEqual(command[1:], ["clean"])

    def test_a_failed_command_is_reported_as_a_sentence(self):
        request = _clean_request("apt-cache")
        completed = Mock(success=False, returncode=100, output="E: locked")

        with patch.object(helper, "_run_streaming", return_value=completed):
            with patch(
                "appector.helper.describe_exit",
                return_value="APT is busy.",
            ) as describe:
                result = self._run(request)

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "APT is busy.")
        describe.assert_called_once()

    def test_the_handler_refuses_when_the_target_grew_since_the_preview(self):
        request = _clean_request("apt-cache")
        grew = cleanup.RulePreview(rule_id="apt-cache", files=99, bytes=9999)

        with patch.object(helper, "_run_streaming") as run:
            result = self._run(request, preview=grew)

        self.assertFalse(result["ok"])
        self.assertIn("changed while you were confirming", result["message"])
        run.assert_not_called()

    def test_a_missing_binary_is_a_clear_refusal(self):
        request = _clean_request("apt-cache")

        with patch.object(helper.shutil, "which", return_value=None):
            result = self._run(request)

        self.assertFalse(result["ok"])
        self.assertIn("not available", result["message"])

    def test_a_walk_rule_holds_the_apt_lock_while_it_deletes(self):
        request = _clean_request("apt-lists")
        deleted = cleanup.RulePreview(
            rule_id="apt-lists", files=5, bytes=4096
        )
        held = []

        @contextmanager
        def fake_lock():
            held.append(True)
            yield

        with patch.object(helper.cleanup, "hold_apt_lock", fake_lock):
            with patch.object(
                helper.cleanup, "delete_walk", return_value=deleted
            ):
                result = self._run(request)

        self.assertTrue(result["ok"])
        self.assertEqual(held, [True])
        self.assertIn("5 file(s)", result["message"])

    def test_a_busy_apt_refuses_instead_of_racing_it(self):
        request = _clean_request("apt-lists")

        with patch.object(
            helper.cleanup,
            "hold_apt_lock",
            side_effect=cleanup.CleanupError("APT or dpkg is busy right now."),
        ):
            with patch.object(helper.cleanup, "delete_walk") as walker:
                result = self._run(request)

        self.assertFalse(result["ok"])
        self.assertIn("busy", result["message"])
        walker.assert_not_called()

    def test_a_user_scoped_rule_cannot_be_requested_at_all(self):
        request = _clean_request("apt-cache")
        user_plan = Plan(
            action="cleanup",
            package_ids=["thumbnails"],
            removed_preview=["files:1", "bytes:1"],
        )
        request["packages"] = ["thumbnails"]
        request["plan"] = _plan_payload(user_plan)
        request["plan_hash"] = user_plan.plan_hash

        with self.assertRaises(helper.RequestError):
            helper.validate_request(request)


if __name__ == "__main__":
    unittest.main()
