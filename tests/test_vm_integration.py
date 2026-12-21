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
PACKAGE = "appector"

# The job writes `dpkg -L appector` here before purging, so the post-removal
# check compares against what the package said it owned instead of a list
# maintained by hand in this file.
OWNED_FILES = Path(
    os.environ.get("APPECTOR_VM_OWNED_FILES", "/tmp/appector-owned-files")
)
# Set only by the step that runs after the purge: the same module also runs
# while the package is still installed, and these tests would fail then.
PACKAGE_REMOVED = os.environ.get("APPECTOR_VM_PACKAGE_REMOVED") == "1"

_ENV_MISSING = []
if not ENABLED:
    _ENV_MISSING.append("APPECTOR_VM_INTEGRATION=1")
if not IS_ROOT:
    _ENV_MISSING.append("root (the disposable integration machine runs as root)")
for name, path in (
    ("apt-get", APT_GET),
    ("dpkg", DPKG),
    ("dpkg-deb", DPKG_DEB),
    ("dpkg-query", DPKG_QUERY),
):
    if path is None:
        _ENV_MISSING.append(name)

_INSTALLED_MISSING = list(_ENV_MISSING)
if not HELPER.is_file():
    _INSTALLED_MISSING.append(f"the installed helper at {HELPER}")
if not POLICY.is_file():
    _INSTALLED_MISSING.append(f"the installed polkit policy at {POLICY}")

_SKIP_REASON = (
    "not a disposable integration machine: needs " + ", ".join(_INSTALLED_MISSING)
)

_REMOVAL_MISSING = list(_ENV_MISSING)
if not PACKAGE_REMOVED:
    _REMOVAL_MISSING.append(
        "APPECTOR_VM_PACKAGE_REMOVED=1 (the post-purge step sets it)"
    )

_REMOVAL_SKIP_REASON = (
    "not checking a removed package: needs " + ", ".join(_REMOVAL_MISSING)
)


def _shipped_paths():
    """The files the .deb installs, named where someone would look for them."""
    icons = [
        f"/usr/share/icons/hicolor/{size}/apps/com.appector.appector.png"
        for size in (
            "16x16",
            "24x24",
            "32x32",
            "48x48",
            "64x64",
            "128x128",
            "256x256",
            "512x512",
        )
    ]
    return [
        f"/usr/bin/{PACKAGE}",
        str(HELPER),
        str(POLICY),
        "/usr/share/applications/com.appector.appector.desktop",
        "/usr/share/metainfo/com.appector.appector.metainfo.xml",
        "/usr/share/man/man1/appector.1.gz",
        "/usr/share/doc/appector/copyright",
        "/usr/share/doc/appector/changelog.gz",
        *icons,
    ]


@unittest.skipIf(_INSTALLED_MISSING, _SKIP_REASON)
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
    return _status_of(FIXTURE)


def _status_of(name: str) -> str:
    result = _proc.run([DPKG_QUERY, "-W", "-f=${Status}", name], timeout=60)
    return result.output.strip()


RESIDUAL_FIXTURE = "appector-integration-residual"
RESIDUAL_CONFFILE = Path("/etc/appector-integration-residual.conf")
MULTIARCH_FIXTURE = "appector-integration-multiarch"


def _build_package(
    directory: Path,
    name: str,
    architecture="all",
    conffile: Path | None = None,
    multi_arch: str | None = None,
) -> Path:
    """Build a fixture .deb; a conffile makes removal leave residual state."""
    staging = directory / f"{name}_1.0_{architecture}"
    control = staging / "DEBIAN"
    control.mkdir(parents=True)
    # Multi-Arch: same is what lets two arch instances coexist at all;
    # without it the second install *replaces* the first, so there is no
    # multiarch situation left to guard against.
    fields = [
        f"Package: {name}",
        "Version: 1.0",
        f"Architecture: {architecture}",
    ]
    if multi_arch is not None:
        fields.append(f"Multi-Arch: {multi_arch}")
    fields += [
        "Maintainer: Appector Integration <integration@example.invalid>",
        f"Description: Appector integration fixture ({architecture})",
        " Installed and removed only by the disposable integration job.",
        "",
    ]
    (control / "control").write_text("\n".join(fields), encoding="utf-8")
    # Distinct payload per architecture: two arch instances of one package
    # must never fight over the same path.
    payload = staging / "usr" / "share" / name / f"README-{architecture}"
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text(
        "Installed and removed only by the disposable Appector integration job.\n",
        encoding="utf-8",
    )
    if conffile is not None:
        (control / "conffiles").write_text(f"{conffile}\n", encoding="utf-8")
        target = staging / str(conffile).lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# fixture configuration\n", encoding="utf-8")

    package = directory / f"{name}_1.0_{architecture}.deb"
    result = _proc.run(
        [DPKG_DEB, "--build", "--root-owner-group", str(staging), str(package)],
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"could not build the fixture package {name}:{architecture}:\n"
            f"{result.output}"
        )
    return package


def _install(package: Path) -> None:
    result = _proc.run([APT_GET, "install", "-y", str(package)], timeout=600)
    if result.returncode != 0:
        raise AssertionError(f"could not install {package}:\n{result.output}")


def _purge(*names: str) -> None:
    _proc.run([APT_GET, "purge", "-y", *names], timeout=600)


@unittest.skipIf(_INSTALLED_MISSING, _SKIP_REASON)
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


@unittest.skipIf(_REMOVAL_MISSING, _REMOVAL_SKIP_REASON)
class PackageRemovalTests(unittest.TestCase):
    """After the package is purged, nothing it shipped may survive.

    ``apt-get purge appector`` runs in the job; this class then checks the
    filesystem against the ``dpkg -L`` list recorded before the purge, so the
    expectation comes from the package itself rather than from a list kept in
    this file. The named paths exist so an empty or missing manifest fails the
    check instead of passing it vacuously.
    """

    def test_the_package_is_gone_from_the_dpkg_database(self):
        status = _proc.run(
            [DPKG_QUERY, "-W", "-f=${Status}", PACKAGE], timeout=60
        )
        self.assertNotEqual(
            status.returncode,
            0,
            f"dpkg still knows the package: {status.output}",
        )

    def test_no_file_the_package_owned_survives(self):
        self.assertTrue(
            OWNED_FILES.is_file(),
            f"the job did not record the package's file list at {OWNED_FILES}",
        )
        owned = [
            line
            for line in OWNED_FILES.read_text(encoding="utf-8").splitlines()
            if line.startswith("/")
        ]
        self.assertGreaterEqual(
            len(owned), 20, f"{OWNED_FILES} lists only {len(owned)} paths"
        )

        survivors = [
            path
            for path in owned
            if Path(path).is_file() or Path(path).is_symlink()
        ]
        self.assertEqual(
            survivors, [], "files the package owned survived the purge"
        )

    def test_the_launcher_helper_and_policy_are_gone(self):
        survivors = [path for path in _shipped_paths() if Path(path).exists()]
        self.assertEqual(
            survivors,
            [],
            "the package's main entry points survived the purge",
        )
        # A leftover helper directory is what a stale pkexec invocation would
        # still execute; an empty one is a residual too.
        self.assertFalse(
            Path("/usr/lib/appector").exists(),
            "the helper directory survived the purge",
        )
        self.assertFalse(
            Path("/usr/share/doc/appector").exists(),
            "the package's documentation directory survived the purge",
        )
        self.assertIsNone(
            shutil.which(PACKAGE), "the launcher is still on PATH"
        )

    def test_no_dpkg_control_files_remain(self):
        leftovers = sorted(
            str(path) for path in Path("/var/lib/dpkg/info").glob(f"{PACKAGE}.*")
        )
        self.assertEqual(
            leftovers,
            [],
            "dpkg kept control files for the removed package",
        )

    def test_the_database_is_consistent_after_the_purge(self):
        audit = _proc.run([DPKG, "--audit"], timeout=120)
        self.assertEqual(
            audit.output.strip().replace("\n", " | "),
            "",
            "dpkg is left in a broken state",
        )


FLATPAK = shutil.which("flatpak")
PKACTION = shutil.which("pkaction")
PKCHECK = shutil.which("pkcheck")
FLATPAK_APP = "com.example.Hero"
FLATPAK_RUNTIME = "org.test.Runtime"
FLATPAK_REMOTE = "appector-fixture"
POLKIT_ENABLED = os.environ.get("APPECTOR_VM_POLKIT") == "1"


def _flatpak_repo(root: Path) -> Path:
    """A tiny offline Flatpak repository: one runtime and one app.

    No network and no SDK download — the runtime's /usr and both metadata
    files are written by hand and exported with flatpak's own tooling, so
    the job installs a real ref instead of a stub.
    """
    runtime = root / "runtime"
    app = root / "app"
    (runtime / "usr").mkdir(parents=True)
    # flatpak treats a build directory as initialized only with both the
    # metadata file and a files/ tree present.
    (runtime / "files").mkdir()
    (runtime / "usr" / "runtime.txt").write_text("fixture runtime\n")
    (runtime / "metadata").write_text(f"[Runtime]\nname={FLATPAK_RUNTIME}\n")
    (app / "files").mkdir(parents=True)
    (app / "files" / "hero.txt").write_text("fixture app\n")
    (app / "metadata").write_text(
        "[Application]\n"
        f"name={FLATPAK_APP}\n"
        f"runtime={FLATPAK_RUNTIME}/x86_64/1.0\n"
    )
    repo = root / "repo"
    for command in (
        [FLATPAK, "build-export", "--runtime", str(repo), str(runtime), "1.0"],
        [FLATPAK, "build-finish", "--command=true", str(app)],
        [FLATPAK, "build-export", str(repo), str(app), "1.0"],
        [FLATPAK, "build-update-repo", str(repo)],
    ):
        result = _proc.run(command, timeout=180)
        if result.returncode != 0:
            raise AssertionError(
                f"could not build the flatpak fixture: {command}\n{result.output}"
            )
    return repo


def _flatpak_install(scope: str, repo: Path) -> None:
    for command in (
        [
            FLATPAK,
            "remote-add",
            f"--{scope}",
            "--no-gpg-verify",
            FLATPAK_REMOTE,
            str(repo),
        ],
        [
            FLATPAK,
            "install",
            f"--{scope}",
            "--noninteractive",
            FLATPAK_REMOTE,
            FLATPAK_APP,
        ],
    ):
        result = _proc.run(command, timeout=300)
        if result.returncode != 0:
            raise AssertionError(
                f"could not install the flatpak fixture for {scope}:\n"
                f"{result.output}"
            )


def _flatpak_installed(scope: str) -> str:
    result = _proc.run(
        [FLATPAK, "list", f"--{scope}", "--app", "--columns=application"],
        timeout=60,
    )
    return result.output


def _flatpak_cleanup(scope: str) -> None:
    _proc.run(
        [FLATPAK, "uninstall", f"--{scope}", "-y", FLATPAK_APP], timeout=300
    )
    _proc.run(
        [FLATPAK, "remote-delete", f"--{scope}", FLATPAK_REMOTE], timeout=120
    )


@unittest.skipIf(_INSTALLED_MISSING, _SKIP_REASON)
class ResidualPurgeTests(unittest.TestCase):
    """A remove (not a purge) leaves rc config; the residual purge ends it.

    This is the real S2/S9 path: dpkg's rc state, the staged conffile
    backup as root, and the purge through the installed helper.
    """

    def test_residual_purge_removes_the_conffile_and_keeps_a_backup(self):
        from appector import residual

        with tempfile.TemporaryDirectory() as temporary:
            package = _build_package(
                Path(temporary),
                RESIDUAL_FIXTURE,
                conffile=RESIDUAL_CONFFILE,
            )
            _install(package)
            try:
                removed = _proc.run(
                    [APT_GET, "remove", "-y", RESIDUAL_FIXTURE], timeout=600
                )
                self.assertEqual(removed.returncode, 0, removed.output)
                self.assertIn(
                    "deinstall ok config-files", _status_of(RESIDUAL_FIXTURE)
                )
                self.assertTrue(
                    RESIDUAL_CONFFILE.exists(),
                    "removing the package took its conffile with it",
                )

                success, message = residual.purge_leftover_configs(
                    [RESIDUAL_FIXTURE]
                )

                self.assertTrue(success, message)
                self.assertFalse(
                    RESIDUAL_CONFFILE.exists(),
                    "the residual purge left the conffile behind",
                )
                self.assertNotIn(
                    "deinstall ok config-files", _status_of(RESIDUAL_FIXTURE)
                )
                self.assertTrue(
                    residual.list_purge_backups(),
                    "no pre-purge conffile backup was written",
                )
            finally:
                _purge(RESIDUAL_FIXTURE)
                if RESIDUAL_CONFFILE.exists():
                    RESIDUAL_CONFFILE.unlink()


@unittest.skipIf(_INSTALLED_MISSING, _SKIP_REASON)
class MultiarchGuardTests(unittest.TestCase):
    """S2: a bare-name purge must not hit the other arch's installed copy."""

    def test_the_guard_refuses_while_the_other_arch_is_installed(self):
        from appector import residual

        added = _proc.run([DPKG, "--add-architecture", "i386"], timeout=120)
        self.assertEqual(added.returncode, 0, added.output)
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                # One conffile *per arch*: without one, removal leaves no rc
                # state at all, and a shared path would make the two arch
                # instances fight over the same file.
                for architecture in ("amd64", "i386"):
                    _install(
                        _build_package(
                            root,
                            MULTIARCH_FIXTURE,
                            architecture,
                            conffile=Path(
                                f"/etc/appector-integration-multiarch-{architecture}.conf"
                            ),
                            multi_arch="same",
                        )
                    )
                try:
                    # dpkg, not apt: apt's cache has no record of a
                    # locally built package under an explicit arch
                    # qualifier ("E: Unable to locate package …:amd64"),
                    # while dpkg addresses the co-installed instance
                    # directly. Both fixtures are Multi-Arch: same, so the
                    # i386 instance really is still installed beside it.
                    removed = _proc.run(
                        [DPKG, "--remove", f"{MULTIARCH_FIXTURE}:amd64"],
                        timeout=600,
                    )
                    self.assertEqual(removed.returncode, 0, removed.output)

                    # Read the states through the guard's own reader, not
                    # dpkg-query's arch-qualified lookup.
                    status = residual._dpkg_status_map()
                    fixture_state = {
                        key: value
                        for key, value in status.items()
                        if MULTIARCH_FIXTURE in key
                    }
                    print("dpkg state after the removal:", fixture_state)
                    print("removal output:", removed.output.strip()[-400:])
                    # dpkg leaves a native, non-multiarch package's name
                    # unqualified, so accept both spellings of the native
                    # instance; the foreign arch is always qualified.
                    native = status.get(
                        f"{MULTIARCH_FIXTURE}:amd64",
                        status.get(MULTIARCH_FIXTURE),
                    )
                    self.assertEqual(native, "rc", fixture_state)
                    self.assertEqual(
                        status.get(f"{MULTIARCH_FIXTURE}:i386"),
                        "ii",
                        fixture_state,
                    )

                    success, message = residual.purge_leftover_configs(
                        [MULTIARCH_FIXTURE]
                    )

                    self.assertFalse(success)
                    self.assertIn("multi-arch", message)
                    self.assertIn("i386", message)
                    # The installed instance must be untouched by the refusal.
                    status = residual._dpkg_status_map()
                    self.assertEqual(
                        status.get(f"{MULTIARCH_FIXTURE}:i386"), "ii"
                    )
                finally:
                    _proc.run(
                        [
                            DPKG,
                            "--purge",
                            f"{MULTIARCH_FIXTURE}:amd64",
                            f"{MULTIARCH_FIXTURE}:i386",
                        ],
                        timeout=600,
                    )
                    for architecture in ("amd64", "i386"):
                        leftover = Path(
                            f"/etc/appector-integration-multiarch-{architecture}.conf"
                        )
                        if leftover.exists():
                            leftover.unlink()
        finally:
            _proc.run([DPKG, "--remove-architecture", "i386"], timeout=120)


_FLATPAK_MISSING = list(_INSTALLED_MISSING)
if FLATPAK is None:
    _FLATPAK_MISSING.append("flatpak")
_FLATPAK_SKIP_REASON = (
    "no real Flatpak to exercise: needs " + ", ".join(_FLATPAK_MISSING)
)


@unittest.skipIf(_FLATPAK_MISSING, _FLATPAK_SKIP_REASON)
class FlatpakScopeTests(unittest.TestCase):
    """F-02 for real: a user-scope removal never touches the system copy."""

    def test_user_and_system_removals_stay_in_their_own_scope(self):
        from types import SimpleNamespace

        from appector import actions

        with tempfile.TemporaryDirectory() as temporary:
            repo = _flatpak_repo(Path(temporary))
            for scope in ("user", "system"):
                _flatpak_install(scope, repo)
            try:
                user_app = SimpleNamespace(
                    name="Hero",
                    manager="Flatpak",
                    package_id=FLATPAK_APP,
                    installation="user",
                    details="",
                )
                success, message = actions.execute_removal(user_app)
                self.assertTrue(success, message)
                self.assertNotIn(FLATPAK_APP, _flatpak_installed("user"))
                self.assertIn(
                    FLATPAK_APP,
                    _flatpak_installed("system"),
                    "the user-scope removal touched the system installation",
                )

                system_app = SimpleNamespace(
                    name="Hero",
                    manager="Flatpak",
                    package_id=FLATPAK_APP,
                    installation="system",
                    details="",
                )
                # The system copy goes through the privileged helper, which
                # re-validates the ref as root.
                success, message = actions.execute_removal(system_app)
                self.assertTrue(success, message)
                self.assertNotIn(FLATPAK_APP, _flatpak_installed("system"))
            finally:
                for scope in ("user", "system"):
                    _flatpak_cleanup(scope)


# ADR-0003 amendment (S-1): the four low-risk update actions are the
# only ones whose active-session consent may be briefly cached; every
# other operation must authenticate on every run.
KEEP_ACTIVE_ACTIONS = {
    "apt-update",
    "apt-upgrade",
    "snap-update",
    "flatpak-update-system",
}


@unittest.skipIf(_INSTALLED_MISSING, _SKIP_REASON)
class PolkitPolicyTests(unittest.TestCase):
    """Every helper action is registered with polkit and demands admin auth.

    ``pkaction`` reads the installed policy directly, so this needs no
    daemon: the file the .deb ships is what polkit would evaluate.
    """

    def test_actions_are_registered_and_require_admin_authentication(self):
        if PKACTION is None:
            self.skipTest("pkaction is not installed")
        from appector import helper

        for action in sorted(helper.ALLOWED_ACTIONS):
            with self.subTest(action=action):
                result = _proc.run(
                    [
                        PKACTION,
                        "--action-id",
                        f"com.appector.appector.{action}",
                        "--verbose",
                    ],
                    timeout=60,
                )
                self.assertEqual(
                    result.returncode,
                    0,
                    f"{action} is not registered with polkit:\n{result.output}",
                )
                # pkaction exits 0 even for an unknown action, so the
                # registration is proven by the policy's contents.
                self.assertNotIn("No action with action id", result.output)
                # ADR-0003 amendment (S-1): allow_active is auth_admin for
                # every operation that changes the installed package set —
                # the administrator authenticates on *every* run, because
                # that prompt is the consent boundary (S-03) and must not
                # be replayed from a earlier authorization. Only the four
                # low-risk update actions keep the briefly-cached
                # auth_admin_keep, so one authentication covers a
                # check-and-update pass.
                # pkaction spells the defaults "implicit active" (older
                # releases said "allow_active").
                if action in KEEP_ACTIVE_ACTIONS:
                    self.assertRegex(
                        result.output,
                        r"(?:allow|implicit) active:\s+auth_admin_keep\b",
                    )
                else:
                    # \b never matches "auth_admin_keep": "_" is a word
                    # character, so there is no boundary before "keep".
                    self.assertRegex(
                        result.output,
                        r"(?:allow|implicit) active:\s+auth_admin\b",
                    )
                # A remote session never authorizes these actions at all,
                # and an inactive local session never gets the cache.
                self.assertRegex(
                    result.output,
                    r"(?:allow|implicit) any:\s+no\b",
                )
                self.assertRegex(
                    result.output,
                    r"(?:allow|implicit) inactive:\s+auth_admin\b",
                )
                self.assertIn(
                    "/usr/lib/appector/appector-helper",
                    result.output,
                    "the action is not bound to the installed helper",
                )


_POLKIT_MISSING = list(_INSTALLED_MISSING)
if not POLKIT_ENABLED:
    _POLKIT_MISSING.append(
        "APPECTOR_VM_POLKIT=1 (set by the step that starts dbus + polkitd)"
    )
if PKCHECK is None:
    _POLKIT_MISSING.append("pkcheck")

_POLKIT_SKIP_REASON = (
    "polkit authorization is not being exercised: needs "
    + ", ".join(_POLKIT_MISSING)
)


@unittest.skipIf(_POLKIT_MISSING, _POLKIT_SKIP_REASON)
class PolkitAuthorizationTests(unittest.TestCase):
    """polkit itself refuses an unprivileged subject and honours a rule.

    An interactive prompt cannot be answered in a headless container, so
    the boundary is checked from the deciding side: without a rule the
    subject is not authorized (the prompt is what stands in the way), and
    with a rule the same subject is authorized.
    """

    USER = "appector-integration"
    ACTION = "com.appector.appector.apt-update"

    def _pkcheck(self, pid):
        return _proc.run(
            [PKCHECK, "--action-id", self.ACTION, "--process", str(pid)],
            timeout=60,
        )

    def test_refusal_without_a_rule_and_authorization_with_one(self):
        import pwd
        import signal
        import subprocess

        try:
            pwd.getpwnam(self.USER)
        except KeyError:
            self.skipTest(f"the {self.USER} account was not created")

        # Popen(user=...) rather than runuser: pkcheck evaluates the
        # *process*, and runuser's own pid belongs to root, so the subject
        # would have been authorized as an administrator.
        subject = subprocess.Popen(["sleep", "120"], user=self.USER)
        try:
            denied = self._pkcheck(subject.pid)
            self.assertNotEqual(
                denied.returncode,
                0,
                "polkit authorized an unprivileged subject with no rule:\n"
                f"{denied.output}",
            )

            rule = Path("/etc/polkit-1/rules.d/50-appector-integration.rules")
            rule.write_text(
                "polkit.addRule(function(action, subject) {\n"
                f'    if (action.id == "{self.ACTION}" &&\n'
                f'        subject.user == "{self.USER}") {{\n'
                "        return polkit.Result.YES;\n"
                "    }\n"
                "});\n",
                encoding="utf-8",
            )
            try:
                # polkitd reloads the rules directory on change; poll instead
                # of restarting the daemon mid-test.
                deadline = time.monotonic() + 30
                granted = self._pkcheck(subject.pid)
                while granted.returncode != 0 and time.monotonic() < deadline:
                    time.sleep(0.5)
                    granted = self._pkcheck(subject.pid)

                self.assertEqual(
                    granted.returncode,
                    0,
                    "the rule did not authorize the subject:\n"
                    f"{granted.output}",
                )
            finally:
                rule.unlink(missing_ok=True)
        finally:
            subject.send_signal(signal.SIGTERM)
            subject.wait(timeout=30)


if __name__ == "__main__":
    unittest.main()
