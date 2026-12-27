"""Disabled Snap revisions (roadmap §14 N-10).

Three layers, one per class:

* the pair vocabulary — what may travel (``name:revision``) and what
  the parser offers (rows snap itself marks disabled);
* the plan gate — the confirmed set plus the root-side re-check that
  a revision is still disabled before anything runs;
* the root helper — request validation and the handler that re-lists
  the live disabled set, then runs snapd's own remove command.
"""

import unittest
from unittest import mock

from appector import helper, plans, snap_revisions
from appector.helper import RequestError
from appector.plans import Plan


SAMPLE = (
    "Name    Version  Rev  Tracking       Publisher  Notes\n"
    "core22  1.0      100  latest/stable  canonical**  -\n"
    "core22  1.0      99   latest/stable  canonical**  disabled\n"
    "browser 147.0.3  7766 latest/stable  example**    disabled\n"
    "foo     2.0      5    latest/stable  someone      -\n"
)


class PairTests(unittest.TestCase):
    def test_the_safe_shapes_are_accepted(self):
        self.assertTrue(snap_revisions.valid_pair("browser:7766"))
        self.assertTrue(snap_revisions.valid_pair("bare-name:1"))
        self.assertEqual(
            snap_revisions.split_pair("browser:7766"), ("browser", "7766")
        )

    def test_anything_else_is_refused(self):
        for bad in (
            "browser",
            "browser:",
            "browser:0",
            "browser:-1",
            "browser:7766:1",
            "Browser:7766",
            "../x:1",
            "",
            None,
            7766,
        ):
            with self.subTest(bad=bad):
                self.assertFalse(snap_revisions.valid_pair(bad))
                self.assertIsNone(snap_revisions.split_pair(bad))

    def test_parse_disabled_only_takes_snaps_own_marker(self):
        self.assertEqual(
            snap_revisions.parse_disabled(SAMPLE),
            [("core22", "99"), ("browser", "7766")],
        )
        self.assertEqual(snap_revisions.parse_disabled(""), [])
        self.assertEqual(snap_revisions.parse_disabled(None), [])

    def test_list_disabled_raises_when_snap_cannot_answer(self):
        with mock.patch.object(
            snap_revisions.shutil, "which", return_value=None
        ):
            with self.assertRaises(OSError) as caught:
                snap_revisions.list_disabled()
        self.assertIn("snap is not installed", str(caught.exception))

        with mock.patch.object(
            snap_revisions.shutil, "which", return_value="/usr/bin/snap"
        ), mock.patch.object(
            snap_revisions.subprocess,
            "run",
            return_value=mock.Mock(
                returncode=1, stderr="snapd is not running", stdout=""
            ),
        ):
            with self.assertRaises(OSError) as caught:
                snap_revisions.list_disabled()
        # The detail is the sentence the caller reports, not a raw dump.
        self.assertEqual(str(caught.exception), "snapd is not running")

    def test_a_payload_that_cannot_be_read_measures_zero(self):
        # No fixture root is needed: an absent file is 0 bytes, never an
        # exception, so a preview still opens on a machine where snapd
        # hides its payloads.
        self.assertEqual(snap_revisions.revision_bytes("no-such-snap", "1"), 0)


class PlanTests(unittest.TestCase):
    PAIRS = (("core22", "99"), ("browser", "7766"))

    def test_the_plan_binds_the_exact_pairs(self):
        plan = snap_revisions.build_plan(self.PAIRS)

        self.assertEqual(plan.action, "snap-revision")
        self.assertEqual(plan.package_ids, ["core22:99", "browser:7766"])
        self.assertIn("2 disabled Snap revisions", plan.text)
        self.assertIn("browser 7766", plan.text)

    def test_the_gate_accepts_the_confirmed_set(self):
        plan = snap_revisions.build_plan(self.PAIRS)

        ok, message = plans.check_snap_revision_plan(
            plan,
            ["core22:99", "browser:7766"],
            {"core22:99", "browser:7766"},
        )
        self.assertTrue(ok, message)

    def test_the_gate_refuses_a_missing_or_foreign_plan(self):
        ok, message = plans.check_snap_revision_plan(
            None, ["core22:99"], {"core22:99"}
        )
        self.assertFalse(ok)
        self.assertIn("plan", message.lower())

        foreign = Plan(action="remove", package_ids=["core22:99"])
        ok, message = plans.check_snap_revision_plan(
            foreign, ["core22:99"], {"core22:99"}
        )
        self.assertFalse(ok)
        self.assertIn("Snap revision", message)

    def test_the_gate_refuses_a_set_that_does_not_match(self):
        plan = snap_revisions.build_plan(self.PAIRS)

        ok, message = plans.check_snap_revision_plan(
            plan, ["core22:99"], {"core22:99"}
        )
        self.assertFalse(ok)
        self.assertIn("does not match", message)

    def test_the_gate_refuses_a_revision_that_is_no_longer_disabled(self):
        plan = snap_revisions.build_plan([("core22", "99")])

        # A revert made it active between preview and confirm.
        ok, message = plans.check_snap_revision_plan(
            plan, ["core22:99"], set()
        )
        self.assertFalse(ok)
        self.assertIn("no longer disabled", message)


def _plan_payload(plan):
    return {
        "action": plan.action,
        "package_ids": plan.package_ids,
        "removed_preview": plan.removed_preview,
        "text": plan.text,
        "plan_hash": plan.plan_hash,
        "effects": plan.effects,
    }


def _request(pairs, plan=None):
    """A well-formed remove-snap-revision request for *pairs*.

    The plan mirrors the request's set (as ``build_plan`` would for a
    valid list), so only the field under test can make validation fail.
    """
    if plan is None:
        plan = Plan(
            action="snap-revision",
            package_ids=list(pairs),
            removed_preview=[],
            text="",
        )
    return {
        "version": 1,
        "action": "remove-snap-revision",
        "nonce": "a" * 32,
        "packages": list(pairs),
        "plan": _plan_payload(plan),
        "plan_hash": plan.plan_hash,
    }


class HelperValidationTests(unittest.TestCase):
    def test_a_well_formed_request_is_accepted(self):
        normalized = helper.validate_request(_request(["core22:99"]))

        self.assertEqual(normalized["action"], "remove-snap-revision")
        self.assertEqual(normalized["packages"], ["core22:99"])
        self.assertEqual(normalized["plan"].action, "snap-revision")

    def test_a_shapeless_token_is_rejected(self):
        for token in ("core22", "core22:0", "../../etc:1"):
            with self.subTest(token=token):
                with self.assertRaises(RequestError) as caught:
                    helper.validate_request(_request([token]))
                self.assertIn("Snap revision pair", str(caught.exception))

    def test_a_plan_is_required(self):
        request = _request(["core22:99"])
        del request["plan"]
        del request["plan_hash"]

        with self.assertRaises(RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("plan", str(caught.exception).lower())

    def test_a_plan_naming_another_set_is_rejected(self):
        plan = snap_revisions.build_plan([("browser", "7766")])
        request = _request(["core22:99"], plan=plan)

        with self.assertRaises(RequestError) as caught:
            helper.validate_request(request)
        self.assertIn("does not match", str(caught.exception))


class HandlerTests(unittest.TestCase):
    def _run(self, pairs, *, disabled, which="/usr/bin/snap",
             success=True):
        """Run the handler with the live list and snap's exit stubbed."""
        request = helper.validate_request(_request(pairs))
        stream = mock.Mock()
        executed = []

        def fake_streaming(_stream, cmd, uses_apt):
            executed.append(cmd)
            return mock.Mock(success=success)

        with mock.patch.object(
            helper.shutil, "which", return_value=which
        ), mock.patch.object(
            snap_revisions,
            "list_disabled",
            return_value=list(disabled),
        ), mock.patch.object(
            helper, "_run_streaming", side_effect=fake_streaming
        ):
            result = helper.handle_remove_snap_revision(request, stream)
        return result, executed

    def test_every_confirmed_pair_runs_snaps_own_remove(self):
        result, executed = self._run(
            ["core22:99", "browser:7766"],
            disabled=[("core22", "99"), ("browser", "7766")],
        )

        self.assertTrue(result["ok"], result["message"])
        self.assertEqual(
            executed,
            [
                ["/usr/bin/snap", "remove", "--revision=99", "--", "core22"],
                [
                    "/usr/bin/snap",
                    "remove",
                    "--revision=7766",
                    "--",
                    "browser",
                ],
            ],
        )
        self.assertIn("OK core22:99", result["message"])

    def test_a_revision_that_is_no_longer_disabled_refuses_first(self):
        # The plan confirmed core22:99, but a refresh replaced it since.
        result, executed = self._run(
            ["core22:99"],
            disabled=[("core22", "101")],
        )

        self.assertFalse(result["ok"])
        self.assertIn("no longer disabled", result["message"])
        self.assertEqual(executed, [])

    def test_a_missing_snap_binary_refuses_without_running(self):
        result, executed = self._run(
            ["core22:99"], disabled=[("core22", "99")], which=None
        )

        self.assertFalse(result["ok"])
        self.assertIn("snap is not available", result["message"])
        self.assertEqual(executed, [])

    def test_a_failed_command_is_reported_per_pair(self):
        result, _executed = self._run(
            ["core22:99"], disabled=[("core22", "99")], success=False
        )

        self.assertFalse(result["ok"])
        self.assertIn("FAILED core22:99", result["message"])


if __name__ == "__main__":
    unittest.main()
