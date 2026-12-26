"""ASYNC-1: OpResult and the central exit-code/stderr → message mapping.

Every dialog-facing message is produced here, so no call site can show
raw command output by accident. The lock wording moved from actions.py
into the GTK-free result module; these tests pin both the mapping and
the re-export that keeps existing importers working.
"""

import unittest

from appector import actions
from appector.result import (
    STATUS_OK,
    apt_lock_busy_message,
    cancelled,
    describe_exit,
    drift,
    failed,
    has_fetch_error,
    is_apt_lock_busy,
    ok,
    op_from_exit,
)

RAW_STDERR = (
    "Reading package lists... Done\n"
    "E: Unable to locate package frobnicator\n"
    "W: Some warnings are also here\n"
    "more noise that must never reach a dialog\n"
)


class OpResultTests(unittest.TestCase):
    def test_ok_result_is_ok_and_only_ok(self):
        result_ok = ok("done")
        self.assertEqual(result_ok.status, STATUS_OK)
        self.assertTrue(result_ok.ok)
        self.assertFalse(result_ok.failed)
        self.assertFalse(result_ok.cancelled)
        self.assertFalse(result_ok.drift)

    def test_failed_carries_exit_code_and_details(self):
        result_failed = failed("boom", exit_code=100, details="raw")
        self.assertTrue(result_failed.failed)
        self.assertEqual(result_failed.exit_code, 100)
        self.assertEqual(result_failed.details, "raw")

    def test_cancelled_defaults_to_exit_130(self):
        self.assertTrue(cancelled().cancelled)
        self.assertEqual(cancelled().exit_code, 130)

    def test_drift_is_distinct_from_failed(self):
        # ADR-0003: a held lock or changed plan refuses the run instead
        # of reporting a generic failure.
        result_drift = drift("state moved")
        self.assertTrue(result_drift.drift)
        self.assertFalse(result_drift.failed)


class DescribeExitTests(unittest.TestCase):
    def test_zero_exit_is_a_failure_sentence_here(self):
        # describe_exit is only ever called for failures; the ok path
        # builds OpResult directly.
        self.assertEqual(
            describe_exit(0, "", "scan"), "scan failed (exit code 0)."
        )

    def test_lock_markers_map_to_the_shared_busy_wording(self):
        message = describe_exit(
            100, "E: Could not get lock /var/lib/dpkg/lock-frontend", "purge"
        )
        self.assertEqual(message, apt_lock_busy_message("the purge run"))
        self.assertIn("Nothing was changed", message)

    def test_timeout_cancel_and_missing_binary_get_canonical_wording(self):
        self.assertEqual(
            describe_exit(124, "", "scan"), "The scan timed out and was stopped."
        )
        self.assertEqual(
            describe_exit(130, "", "purge"), "The purge was cancelled."
        )
        self.assertIn(
            "not installed", describe_exit(127, "", "purge")
        )

    def test_apt_error_line_is_quoted_and_the_rest_dropped(self):
        message = describe_exit(100, RAW_STDERR, "Leftover configuration check")
        self.assertIn("Unable to locate package frobnicator", message)
        self.assertNotIn("more noise", message)
        self.assertNotIn("Reading package lists", message)

    def test_a_fetch_error_quotes_the_reason_beneath_it(self):
        # Screenshot regression: apt's per-source failures put the why
        # (404, DNS, TLS) on the indented lines under "Err:N <url>".
        # Quoting only the first line showed an error number and a URL
        # with no clue what went wrong.
        output = (
            "Err:8 https://ell-shad.github.io/appector stable InRelease\n"
            "  404  Not Found [IP: 185.199.108.153 443]\n"
            "W: Some index files failed to download. They have been "
            "ignored, or old ones used instead.\n"
        )
        message = describe_exit(100, output, "APT lists refresh")
        self.assertIn(
            "Err:8 https://ell-shad.github.io/appector stable InRelease",
            message,
        )
        self.assertIn("404", message)
        self.assertIn("Not Found", message)
        # Only the failed source's block is quoted, not apt's epilogue.
        self.assertNotIn("Some index files failed", message)

    def test_a_fetch_error_without_a_reason_stays_one_line(self):
        message = describe_exit(100, "Err:9 http://example.test dist\n", "scan")
        self.assertEqual(message, "scan failed: Err:9 http://example.test dist")

    def test_has_fetch_error_only_accepts_apt_err_blocks(self):
        self.assertTrue(has_fetch_error("Err:8 https://x.test stable\n"))
        self.assertTrue(has_fetch_error("Get:1 http://x.test\nErr:1 http://y.test\n"))
        self.assertFalse(has_fetch_error("E: Unable to locate package x\n"))
        self.assertFalse(has_fetch_error("W: Some index files failed to download.\n"))
        self.assertFalse(has_fetch_error(""))

    def test_non_apt_failure_falls_back_to_the_exit_code(self):
        message = describe_exit(3, "no structured error here", "scan")
        self.assertEqual(message, "scan failed (exit code 3).")

    def test_exception_text_without_exit_code_uses_first_line(self):
        message = describe_exit(None, "Could not list residual configs.\nmore", "check")
        self.assertEqual(message, "check failed: Could not list residual configs.")

    def test_empty_output_degrades_to_a_generic_sentence(self):
        self.assertEqual(describe_exit(None, "", "scan"), "scan failed.")
        self.assertEqual(describe_exit(1, "", "scan"), "scan failed (exit code 1).")

    def test_message_is_capped(self):
        message = describe_exit(1, "E: " + "x" * 5000, "scan")
        self.assertLessEqual(len(message), 300)


class OpFromExitTests(unittest.TestCase):
    def test_zero_is_ok_with_output_as_details(self):
        built = op_from_exit(0, "3 upgraded", "update")
        self.assertTrue(built.ok)
        self.assertEqual(built.exit_code, 0)
        self.assertEqual(built.details, "3 upgraded")

    def test_cancelled_run_reports_cancelled_not_failed(self):
        built = op_from_exit(130, "Command was cancelled.", "purge")
        self.assertTrue(built.cancelled)
        self.assertIn("cancelled", built.message)

    def test_held_lock_reports_drift_not_failure(self):
        built = op_from_exit(100, "E: Could not get lock", "purge")
        self.assertTrue(built.drift)
        self.assertIn("Another package manager", built.message)

    def test_plain_failure_maps_the_message_and_keeps_details(self):
        built = op_from_exit(100, RAW_STDERR, "purge")
        self.assertTrue(built.failed)
        self.assertIn("Unable to locate package", built.message)
        self.assertNotIn("more noise", built.message)
        self.assertEqual(built.details, RAW_STDERR.strip())


class LockWordingReExportTests(unittest.TestCase):
    """actions.py keeps its public names after the move to result.py."""

    def test_actions_reexports_the_shared_helpers(self):
        self.assertIs(actions.apt_lock_busy_message, apt_lock_busy_message)
        self.assertIs(actions.is_apt_lock_busy, is_apt_lock_busy)

    def test_is_apt_lock_busy_detects_the_markers(self):
        self.assertTrue(is_apt_lock_busy("E: Could not get lock /x"))
        self.assertFalse(is_apt_lock_busy("E: Unable to locate package x"))

    def test_result_module_imports_without_gtk(self):
        # ASYNC-1: workers build results off the GTK thread; importing
        # the module must never pull in gi.
        import appector.result as module

        self.assertNotIn("gi", module.__dict__)


if __name__ == "__main__":
    unittest.main()
