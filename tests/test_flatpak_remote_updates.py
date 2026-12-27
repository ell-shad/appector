"""Flatpak update checks isolate remotes within each installation scope.

Flatpak's own ``remote-ls --updates`` without a remote argument loads every
enabled remote and aborts the whole scope when one remote's summary cannot be
verified, hiding updates from healthy remotes. Appector now queries each
enabled origin remote of installed refs separately, so a broken remote is
reported by name beside the other remotes' results while unused, disabled or
removed remotes are never contacted.
"""

import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from appector import actions

FLATPAK = "/usr/bin/flatpak"


def _result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(
        returncode=returncode, stdout=stdout, stderr=stderr
    )


class FlatpakRemoteUpdateTests(unittest.TestCase):
    def _check(self, responses, *, deadline=None):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            self.assertEqual(command[0], FLATPAK)
            scope = "--user" if "--user" in command else "--system"
            if command[1] == "list":
                self.assertEqual(command[2], scope)
                self.assertEqual(command[3], "--all")
                self.assertEqual(command[4], "--columns=origin")
                return responses.get(("list", scope), _result())
            if command[1] == "remotes":
                self.assertEqual(command[2], scope)
                self.assertEqual(command[3], "--columns=name")
                value = responses[("remotes", scope)]
                if isinstance(value, Exception):
                    raise value
                return value
            if command[1] == "remote-ls":
                self.assertEqual(command[2], "--updates")
                self.assertEqual(command[3], scope)
                self.assertEqual(command[-2], "--")
                remote = command[-1]
                value = responses[("remote-ls", scope, remote)]
                if isinstance(value, Exception):
                    raise value
                return value
            self.fail(f"unexpected flatpak command: {command}")

        with patch(
            "appector.actions.shutil.which",
            side_effect=lambda name: FLATPAK if name == "flatpak" else None,
        ), patch(
            "appector.actions.subprocess.run", side_effect=fake_run
        ):
            success, result = actions.check_available_updates(
                interactive=False,
                deadline=deadline,
                include_restart_hints=False,
            )
        return success, result, calls

    def test_a_broken_remote_does_not_hide_a_healthy_remotes_updates(self):
        responses = {
            ("list", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("remotes", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("remote-ls", "--user", "flathub"): _result(
                stdout=(
                    "org.example.browser\t128.0\tstable\tflathub\n"
                )
            ),
            ("remote-ls", "--user", "flatpark"): _result(
                returncode=1,
                stderr=(
                    "error: Unable to load summary from remote flatpark: "
                    "public key not found\n"
                    "second line must never reach the dialog\n"
                ),
            ),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(
            [u for u in result["updates"] if u["manager"] == "Flatpak"],
            [
                {
                    "manager": "Flatpak",
                    "scope": "user",
                    "id": "org.example.browser",
                    "detail": "128.0 · stable · flathub",
                    # N-12: the origin and the exact ref travel for the
                    # changelog pane (this mock answered with the four
                    # columns of an older flatpak, so no ref came back).
                    "remote": "flathub",
                    "ref": "",
                }
            ],
        )
        self.assertIn(("Flatpak (user)", 1), result["checks"])
        self.assertIn(("Flatpak (system)", 0), result["checks"])
        self.assertTrue(
            any(
                error.startswith(
                    "Flatpak update check (user, flatpark) failed: error: "
                    "Unable to load summary from remote flatpark"
                )
                for error in result["errors"]
            ),
            result["errors"],
        )
        self.assertNotIn(
            "second line", " ".join(result["errors"])
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 1, "status": "error"},
        )
        self.assertEqual(
            by_source["Flatpak (system)"],
            {"source": "Flatpak (system)", "count": 0, "status": "ok"},
        )
        # Every remote query names its remote after the option terminator;
        # no all-remotes query is issued.
        remote_calls = [c for c in calls if c[1] == "remote-ls"]
        self.assertEqual(
            sorted(c[-1] for c in remote_calls), ["flathub", "flatpark"]
        )
        # N-12: the query also reads the exact ref, so the changelog
        # pane never has to guess a branch from an id.
        for call in remote_calls:
            self.assertIn(
                "--columns=application,version,branch,origin,ref", call
            )

    def test_no_installed_refs_does_not_query_configured_remotes(self):
        # The host may have a configured remote with a broken keyring; with
        # no installed refs from it, no summary load is needed at all.
        success, result, calls = self._check({})

        self.assertTrue(success)
        self.assertEqual(result["updates"], [])
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            dict(result["checks"]),
            {"Flatpak (user)": 0, "Flatpak (system)": 0},
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"]["status"], "ok"
        )
        self.assertEqual(
            by_source["Flatpak (system)"]["status"], "ok"
        )
        self.assertEqual(
            [c for c in calls if c[1] in {"remotes", "remote-ls"}], []
        )

    def test_healthy_remotes_and_scopes_aggregate_independently(self):
        responses = {
            ("list", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("list", "--system"): _result(stdout="friendlyhub\n"),
            ("remotes", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("remotes", "--system"): _result(stdout="friendlyhub\n"),
            ("remote-ls", "--user", "flathub"): _result(
                stdout="org.example.browser\t128.0\tstable\tflathub\n"
            ),
            ("remote-ls", "--user", "flatpark"): _result(
                stdout="org.example.GraphicsEditor\t2.10.38\tstable\tflatpark\n"
            ),
            ("remote-ls", "--system", "friendlyhub"): _result(
                stdout="org.example.Calculator\t46.0\tstable\tfriendlyhub\n"
            ),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            sorted(
                (u["scope"], u["id"], u["detail"])
                for u in result["updates"]
                if u["manager"] == "Flatpak"
            ),
            [
                ("system", "org.example.Calculator", "46.0 · stable · friendlyhub"),
                ("user", "org.example.GraphicsEditor", "2.10.38 · stable · flatpark"),
                ("user", "org.example.browser", "128.0 · stable · flathub"),
            ],
        )
        self.assertIn(("Flatpak (user)", 2), result["checks"])
        self.assertIn(("Flatpak (system)", 1), result["checks"])
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 2, "status": "ok"},
        )
        self.assertEqual(
            by_source["Flatpak (system)"],
            {"source": "Flatpak (system)", "count": 1, "status": "ok"},
        )
        self.assertEqual(
            sorted(c[-1] for c in calls if c[1] == "remote-ls"),
            ["flathub", "flatpark", "friendlyhub"],
        )

    def test_a_remote_timeout_is_reported_without_dropping_others(self):
        responses = {
            ("list", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("remotes", "--user"): _result(stdout="flathub\nflatpark\n"),
            ("remote-ls", "--user", "flathub"): _result(
                stdout="org.example.browser\t128.0\tstable\tflathub\n"
            ),
            ("remote-ls", "--user", "flatpark"): subprocess.TimeoutExpired(
                cmd=["flatpak", "remote-ls"], timeout=120
            ),
        }

        success, result, _calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(len(result["updates"]), 1)
        self.assertIn(
            "The Flatpak update check (user, flatpark) timed out and was "
            "stopped.",
            result["errors"],
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 1, "status": "error"},
        )

    def test_an_origin_listing_failure_reports_the_scope(self):
        responses = {
            ("list", "--user"): _result(
                returncode=1,
                stderr=(
                    "error: Unable to list installed refs\n"
                    "other output\n"
                ),
            ),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)  # system scope still answered
        self.assertIn(
            "Flatpak update check (user) failed: error: Unable to list "
            "installed refs",
            result["errors"],
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 0, "status": "error"},
        )
        self.assertEqual(
            [c for c in calls if c[1] == "remote-ls"], []
        )

    def test_an_expired_budget_skips_the_scope_before_any_query(self):
        success, result, calls = self._check(
            {}, deadline=time.monotonic() - 1
        )

        self.assertFalse(success)
        self.assertEqual(calls, [])
        self.assertTrue(
            any(
                "Flatpak update check (user) skipped: the check ran out "
                "of its time budget." in error
                for error in result["errors"]
            ),
            result["errors"],
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 0, "status": "skipped"},
        )

    def test_columns_header_is_not_parsed_as_an_update(self):
        responses = {
            ("list", "--user"): _result(stdout="flathub\n"),
            ("remotes", "--user"): _result(stdout="flathub\n"),
            ("remote-ls", "--user", "flathub"): _result(
                stdout=(
                    "application\tversion\tbranch\torigin\n"
                    "org.example.browser\t128.0\tstable\tflathub\n"
                )
            ),
        }

        success, result, _calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(
            [u["id"] for u in result["updates"]],
            ["org.example.browser"],
        )
        self.assertIn(("Flatpak (user)", 1), result["checks"])

    def test_disabled_or_removed_origin_remotes_are_not_queried(self):
        responses = {
            ("list", "--user"): _result(
                stdout="flathub\noldremote\ndisabledremote\n"
            ),
            ("remotes", "--user"): _result(stdout="flathub\n"),
            ("remote-ls", "--user", "flathub"): _result(
                stdout="org.example.browser\t128.0\tstable\tflathub\n"
            ),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            [c[-1] for c in calls if c[1] == "remote-ls"], ["flathub"]
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 1, "status": "ok"},
        )

    def test_only_disabled_origins_report_no_updates(self):
        responses = {
            ("list", "--user"): _result(stdout="disabledremote\n"),
            ("remotes", "--user"): _result(stdout="flathub\n"),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            [c for c in calls if c[1] == "remote-ls"], []
        )
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 0, "status": "ok"},
        )

    def test_an_enabled_remote_listing_failure_reports_the_scope(self):
        responses = {
            ("list", "--user"): _result(stdout="flathub\n"),
            ("remotes", "--user"): _result(
                returncode=1,
                stderr=(
                    "error: Unable to list remotes\n"
                    "second line must never reach the dialog\n"
                ),
            ),
        }

        success, result, calls = self._check(responses)

        self.assertTrue(success)
        self.assertIn(
            "Flatpak update check (user) failed: error: Unable to list "
            "remotes",
            result["errors"],
        )
        self.assertNotIn("second line", " ".join(result["errors"]))
        by_source = {s["source"]: s for s in result["sources"]}
        self.assertEqual(
            by_source["Flatpak (user)"],
            {"source": "Flatpak (user)", "count": 0, "status": "error"},
        )
        self.assertEqual(
            [c for c in calls if c[1] == "remote-ls"], []
        )


if __name__ == "__main__":
    unittest.main()
