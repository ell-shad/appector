"""The polkit policy and the helper must agree on what can be authorized."""

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from appector import helper
from appector.helper_client import HELPER_PATH

POLICY_PATH = (
    Path(__file__).resolve().parent.parent
    / "helper"
    / "com.appector.appector.policy"
)
HELPER_SOURCE = Path(__file__).resolve().parent.parent / "helper" / "appector-helper"

EXEC_PATH_KEY = "org.freedesktop.policykit.exec.path"
ARGV1_KEY = "org.freedesktop.policykit.exec.argv1"

# ADR-0003 amendment (S-1): only the low-risk update actions keep a
# briefly-cached administration consent; every operation that changes the
# installed package set authenticates on every run.
KEEP_ACTIVE = {
    "apt-update",
    "apt-upgrade",
    "snap-update",
    "flatpak-update-system",
}


def _policy():
    # S314: the policy is a reviewed file in this repository, not input from
    # a request or a package; no external entities are resolved by ElementTree.
    return ET.parse(POLICY_PATH).getroot()  # noqa: S314


def _annotations(action):
    return {
        annotation.get("key"): (annotation.text or "").strip()
        for annotation in action.findall("annotate")
    }


class PolkitPolicyTests(unittest.TestCase):
    def test_every_helper_action_has_a_policy_action(self):
        ids = {
            action.get("id").removeprefix("com.appector.appector.")
            for action in _policy().findall("action")
        }
        self.assertEqual(ids, set(helper.ALLOWED_ACTIONS))

    def test_actions_execute_the_installed_helper(self):
        for action in _policy().findall("action"):
            annotations = _annotations(action)
            self.assertEqual(
                annotations.get(EXEC_PATH_KEY),
                str(HELPER_PATH),
                action.get("id"),
            )
            self.assertEqual(
                annotations.get(ARGV1_KEY),
                action.get("id").removeprefix("com.appector.appector."),
                action.get("id"),
            )

    def test_no_action_is_authorized_without_authentication(self):
        for action in _policy().findall("action"):
            defaults = action.find("defaults")
            self.assertIsNotNone(defaults, action.get("id"))
            for key in ("allow_any", "allow_inactive", "allow_active"):
                value = (defaults.findtext(key, default="") or "").strip()
                self.assertNotEqual(value, "yes", f"{action.get('id')} {key}")
                self.assertTrue(value, f"{action.get('id')} {key} is empty")

    def test_authorization_defaults_match_the_reviewed_matrix(self):
        """S-1 (phase 0.5): no remote sessions, no cached removals.

        ``allow_any`` is ``no`` (a remote session never authorizes),
        ``allow_inactive`` is ``auth_admin`` (an inactive local session
        authenticates every time), and ``allow_active`` is ``auth_admin``
        for everything that installs or removes — ``auth_admin_keep``
        only for the four low-risk update actions, so one authentication
        covers a check-and-update pass without ever caching a removal.
        """
        actions = _policy().findall("action")
        ids = {
            action.get("id").removeprefix("com.appector.appector.")
            for action in actions
        }
        # A stale id in the keep set would otherwise pass unnoticed.
        self.assertTrue(KEEP_ACTIVE <= ids, KEEP_ACTIVE - ids)

        for action in actions:
            action_id = action.get("id").removeprefix("com.appector.appector.")
            defaults = action.find("defaults")
            self.assertEqual(
                (defaults.findtext("allow_any", default="") or "").strip(),
                "no",
                f"{action_id} allow_any",
            )
            self.assertEqual(
                (defaults.findtext("allow_inactive", default="") or "").strip(),
                "auth_admin",
                f"{action_id} allow_inactive",
            )
            expected = "auth_admin_keep" if action_id in KEEP_ACTIVE else "auth_admin"
            self.assertEqual(
                (defaults.findtext("allow_active", default="") or "").strip(),
                expected,
                f"{action_id} allow_active",
            )

    def test_actions_have_a_message(self):
        for action in _policy().findall("action"):
            self.assertTrue(
                (action.findtext("message", default="") or "").strip(),
                action.get("id"),
            )


class InstalledHelperTests(unittest.TestCase):
    def test_helper_source_runs_the_system_interpreter(self):
        first_line = HELPER_SOURCE.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/python3")

    def test_helper_path_is_absolute_and_outside_home(self):
        self.assertTrue(HELPER_PATH.is_absolute())
        self.assertEqual(str(HELPER_PATH), "/usr/lib/appector/appector-helper")

    def test_helper_does_not_cache_bytecode_in_the_package_directory(self):
        """A helper run must not leave unowned .pyc files next to it.

        /usr/lib/appector belongs to the .deb; a cache written there at
        runtime survives `apt-get purge` and kept the directory alive after
        the package was removed.
        """
        lines = [
            line.strip()
            for line in HELPER_SOURCE.read_text(encoding="utf-8").splitlines()
        ]
        setting = "sys.dont_write_bytecode = True"
        self.assertIn(setting, lines)
        imported = next(
            index
            for index, line in enumerate(lines)
            if line.startswith("from appector.helper import")
        )
        self.assertLess(
            lines.index(setting),
            imported,
            "bytecode caching is disabled only after the appector import",
        )


if __name__ == "__main__":
    unittest.main()
