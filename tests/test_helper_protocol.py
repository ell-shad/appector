"""TEST-1: end-to-end protocol tests against a fake helper script.

The installed helper needs root and polkit, so its protocol was covered by
unit tests with patched pipes. These tests run a real child process
(`tests/fake_helper.py`, selected through APECTOR_HELPER) and check the
client's framing rules: nonce, strict sequence numbers, a terminal result,
and the malformed frames that must end the session instead of being
guessed past.
"""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from appector import helper_client

FAKE_HELPER = Path(__file__).with_name("fake_helper.py")


class FakeHelperProtocolTests(unittest.TestCase):
    def run_mode(self, mode):
        script = FAKE_HELPER
        self.assertTrue(script.is_file(), script)
        self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")
        with (
            patch.dict(os.environ, {
                "APECTOR_HELPER": str(script),
                "FAKE_HELPER_MODE": mode,
            }),
            # Root skips the pkexec prefix; the script is the helper itself.
            patch.object(helper_client.os, "geteuid", return_value=0),
        ):
            return helper_client.run_helper("apt-update")

    def test_happy_path_returns_the_result_and_streams_output(self):
        lines = []
        with (
            patch.dict(os.environ, {
                "APECTOR_HELPER": str(FAKE_HELPER),
                "FAKE_HELPER_MODE": "ok",
            }),
            patch.object(helper_client.os, "geteuid", return_value=0),
        ):
            result = helper_client.run_helper(
                "apt-update", output_callback=lines.append
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "Removed demo-pkg.")
        self.assertEqual(lines, ["line one", "line two"])
        self.assertEqual(
            [event["type"] for event in result.events],
            ["start", "output", "output", "result"],
        )
        self.assertEqual(
            [event["seq"] for event in result.events], [1, 2, 3, 4]
        )

    def test_sequence_gap_ends_the_session(self):
        with self.assertRaises(helper_client.HelperProtocolError) as caught:
            self.run_mode("bad-seq")
        self.assertIn("sequence broke at 99", str(caught.exception))

    def test_foreign_nonce_ends_the_session(self):
        with self.assertRaises(helper_client.HelperProtocolError) as caught:
            self.run_mode("foreign-nonce")
        self.assertIn("nonce", str(caught.exception))

    def test_missing_nonce_ends_the_session(self):
        with self.assertRaises(helper_client.HelperProtocolError) as caught:
            self.run_mode("no-nonce")
        self.assertIn("nonce", str(caught.exception))

    def test_exit_without_result_is_reported(self):
        with self.assertRaises(helper_client.HelperProtocolError) as caught:
            self.run_mode("silent")
        self.assertIn("did not return a result", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
