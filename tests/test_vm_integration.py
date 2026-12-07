"""Disposable-machine integration tier (TEST-1).

Everywhere else these tests skip; they run only when ``APPECTOR_VM_INTEGRATION=1``
on a throwaway Ubuntu machine where the built ``.deb`` has just been installed
and the suite runs as root. That is the one place the real contract can be
checked end to end:

* the package really installs its helper and polkit policy;
* cancelling a real ``apt-get remove`` through the installed helper SIGTERMs
  apt while dpkg is running a maintainer script, dpkg finishes that package,
  and nothing is left half configured.

The fixture package is built here (a ``prerm`` that sleeps) so no repository
package is harmed. This module deliberately does not run under the normal
unit tier: it installs packages and edits the system.
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from appector import __version__, _proc, helper_client
from appector.plans import Plan

ENABLED = os.environ.get("APPECTOR_VM_INTEGRATION") == "1"
IS_ROOT = os.geteuid() == 0
HELPER = Path("/usr/lib/appector/appector-helper")
POLICY = Path("/usr/share/polkit-1/actions/com.appector.appector.policy")
LAUNCHER = Path("/usr/bin/appector")
APT_GET = shutil.which("apt-get")
DPKG = shutil.which("dpkg")
DPKG_DEB = shutil.which("dpkg-deb")
DPKG_QUERY = shutil.which("dpkg-query")

FIXTURE = "appector-integration-cancel"

_MISSING = []
if not ENABLED:
    _MISSING.append("APPECTOR_VM_INTEGRATION=1")
if not IS_ROOT:
    _MISSING.append("root (the disposable integration machine runs as root)")
if not HELPER.is_file():
    _MISSING.append(f"the installed helper at {HELPER}")
if not POLICY.is_file():
    _MISSING.append(f"the installed polkit policy at {POLICY}")
for name, path in (
    ("apt-get", APT_GET),
    ("dpkg", DPKG),
    ("dpkg-deb", DPKG_DEB),
    ("dpkg-query", DPKG_QUERY),
):
    if path is None:
        _MISSING.append(name)

_SKIP_REASON = "not a disposable integration machine: needs " + ", ".join(_MISSING)


@unittest.skipIf(_MISSING, _SKIP_REASON)
class InstalledPackageTests(unittest.TestCase):
    """The built .deb, installed the way a user installs it."""

    def test_helper_and_policy_are_installed_where_the_client_expects(self):
        helper = HELPER.stat()
        self.assertTrue(helper.st_mode & 0o111, "the helper is not executable")
        self.assertEqual(helper.st_uid, 0)
        self.assertFalse(helper.st_mode & 0o022, "the helper is group/world-writable")

        policy = POLICY.stat()
        self.assertEqual(policy.st_uid, 0)
        self.assertFalse(policy.st_mode & 0o022)

        self.assertEqual(helper_client.helper_path(), HELPER)

    def test_installed_launcher_runs_the_packaged_application(self):
        result = _proc.run([str(LAUNCHER), "--version"], timeout=60)

        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn(__version__, result.output)


def _wait_for_file(path: Path, timeout: float) -> bool:
    """Wait for dpkg to finish a maintainer script that runs after a cancel."""
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    return path.exists()


def _build_slow_package(directory: Path, started: Path, done: Path) -> Path:
    """Build a .deb whose prerm takes long enough to cancel mid-transaction."""
    staging = directory / f"{FIXTURE}_1.0_all"
    control = staging / "DEBIAN"
    control.mkdir(parents=True)
    (control / "control").write_text(
        "\n".join(
            (
                f"Package: {FIXTURE}",
                "Version: 1.0",
                "Architecture: all",
                "Maintainer: Appector Integration <integration@example.invalid>",
                "Description: Appector cancellation fixture",
                " Installed and removed only by the disposable integration job.",
                "",
            )
        ),
        encoding="utf-8",
    )
    # prerm runs under dpkg: the marker proves dpkg was allowed to finish the
    # package instead of being killed mid-transaction by the cancel.
    prerm = control / "prerm"
    prerm.write_text(
        "#!/bin/sh\nset -e\n"
        f"touch {started}\n"
        "sleep 5\n"
        f"touch {done}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    prerm.chmod(0o755)

    # One small payload file keeps the fixture an ordinary package instead
    # of an empty one that some packaging tooling handles specially.
    payload = staging / "usr" / "share" / FIXTURE
    payload.mkdir(parents=True)
    (payload / "README").write_text(
        "Removed by the disposable Appector integration job.\n",
        encoding="utf-8",
    )

    package = directory / f"{FIXTURE}_1.0_all.deb"
    result = _proc.run(
        [DPKG_DEB, "--build", "--root-owner-group", str(staging), str(package)],
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(f"could not build the fixture package:\n{result.output}")
    return package


def _package_status() -> str:
    result = _proc.run(
        [DPKG_QUERY, "-W", "-f=${Status}", FIXTURE], timeout=60
    )
    return result.output.strip()


@unittest.skipIf(_MISSING, _SKIP_REASON)
class RealAptCancellationTests(unittest.TestCase):
    """Cancel a real apt removal while dpkg is inside the package's prerm."""

    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temporary.name)
        cls.started = Path("/var/tmp") / f"{FIXTURE}-prerm-started-{os.getpid()}"
        cls.marker = Path("/var/tmp") / f"{FIXTURE}-prerm-done-{os.getpid()}"
        for path in (cls.started, cls.marker):
            if path.exists():
                path.unlink()
        cls.package = _build_slow_package(cls.root, cls.started, cls.marker)

        installed = _proc.run(
            [APT_GET, "install", "-y", str(cls.package)], timeout=600
        )
        if installed.returncode != 0:
            cls._temporary.cleanup()
            raise AssertionError(
                f"could not install the fixture package:\n{installed.output}"
            )

    @classmethod
    def tearDownClass(cls):
        _proc.run([APT_GET, "purge", "-y", FIXTURE], timeout=600)
        for path in (cls.started, cls.marker):
            if path.exists():
                path.unlink()
        cls._temporary.cleanup()

    def test_helper_cancel_lets_dpkg_finish_the_package(self):
        self.assertIn("install ok installed", _package_status())

        plan = Plan(
            action="remove",
            package_ids=[FIXTURE],
            removed_preview=[FIXTURE],
        )
        cancel = threading.Event()

        # Cancel only once dpkg is provably inside this package's prerm, so the
        # stop lands on apt while dpkg is mid-transaction. Triggering on apt's
        # "Removing" line races dpkg and can kill the run before prerm starts.
        def _cancel_from_prerm():
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and not self.started.exists():
                time.sleep(0.05)
            cancel.set()

        threading.Thread(target=_cancel_from_prerm, daemon=True).start()

        began = time.monotonic()
        result = helper_client.remove_apt(
            [FIXTURE], plan, cancel=cancel, output_callback=lambda _line: None
        )
        elapsed = time.monotonic() - began

        self.assertTrue(
            self.started.exists(), "dpkg never reached the package's prerm"
        )
        self.assertIn(
            "output",
            [event.get("type") for event in result.events],
            "the helper streamed no output",
        )
        self.assertTrue(result.cancelled, result.message)
        self.assertFalse(result.ok)
        # SIGTERM goes to apt, not to dpkg: the prerm finishes and writes the
        # marker even though the operation was cancelled.
        self.assertTrue(
            _wait_for_file(self.marker, 30),
            "dpkg's prerm was killed mid-package instead of finishing",
        )
        # The run finished well inside apt's 90 s grace, so apt exited after
        # the current package rather than hanging until the escalation.
        self.assertLess(elapsed, 60)

        # dpkg finishes the package after apt is gone; wait for the package to
        # leave the installed state before auditing it.
        deadline = time.monotonic() + 30
        while "install ok installed" in _package_status() and time.monotonic() < deadline:
            time.sleep(0.1)

        audit = _proc.run([DPKG, "--audit"], timeout=120)
        self.assertEqual(
            audit.output.strip().replace("\n", " | "),
            "",
            "dpkg is left in a broken state",
        )
        self.assertNotIn("install ok installed", _package_status())


if __name__ == "__main__":
    unittest.main()
