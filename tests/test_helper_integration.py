"""Integration: run ``apt-update`` through the installed helper.

This exercises the real privileged path, not fakes: the client locates the
installed helper, writes one protocol request, and the helper refreshes
/var/lib/apt/lists as root. It therefore skips unless this machine has the
helper, a polkit policy that authorizes ``apt-update``, apt-get, and root
(pkexec cannot prompt in a test, so the client calls the helper directly).

Kept separate from the unit tier because it changes the package lists for
the whole system. Run it on the VM tier after installing the .deb.
"""

import os
import shutil
import unittest
from pathlib import Path

from appector import helper_client

POLICY_PATH = Path("/usr/share/polkit-1/actions/com.appector.appector.policy")


def _installed_helper():
    try:
        return helper_client.helper_path()
    except helper_client.HelperUnavailable:
        return None


def _policy_authorizes_apt_update():
    try:
        policy = POLICY_PATH.read_text(encoding="utf-8")
    except OSError:
        return False
    return (
        'id="com.appector.appector.apt-update"' in policy
        and ">apt-update</annotate>" in policy
    )


_HELPER = _installed_helper()
_POLICY_OK = _policy_authorizes_apt_update()
_APT_GET = shutil.which("apt-get")
_IS_ROOT = os.geteuid() == 0


def _missing_prerequisites():
    missing = []
    if _HELPER is None:
        missing.append("the installed Appector helper")
    if not _POLICY_OK:
        missing.append("a polkit policy authorizing apt-update")
    if _APT_GET is None:
        missing.append("apt-get")
    if not _IS_ROOT:
        missing.append("root (pkexec cannot prompt in a test)")
    return missing


_MISSING = _missing_prerequisites()


@unittest.skipUnless(
    not _MISSING,
    "needs " + ", ".join(_MISSING) if _MISSING else "integration prerequisites",
)
class AptUpdateRealHelperTests(unittest.TestCase):
    def test_apt_update_reports_a_result_through_the_real_helper(self):
        result = helper_client.run_helper("apt-update")

        event_types = [event.get("type") for event in result.events]
        self.assertIn("start", event_types)
        self.assertIn("result", event_types)
        self.assertEqual(result.events[0].get("action"), "apt-update")
        self.assertTrue(result.message)
        if not result.ok:
            # A lock, an offline mirror, or a broken source is a real answer
            # from apt-get, but it must still carry an exit code.
            self.assertIsNotNone(result.returncode)


if __name__ == "__main__":
    unittest.main()
