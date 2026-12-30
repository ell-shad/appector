"""Batch .deb review and install operations (ADR-0002 extraction, A-03)."""

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
from email.parser import Parser
from pathlib import Path

from .. import helper_client
from .._proc import _log_action, _run_command_raw
from ..paths import cache_dir
from ..helper_client import HelperUnavailable
from ..plans import Plan
from ..policy import (
    _parse_apt_simulation_install_set,
    _parse_apt_simulation_removed_packages,
)

from .shared import _maybe_delete_source_file


class AlreadyInstalledMessage(str):
    """An informational outcome: the exact version is already installed.

    ``review_deb_batch`` returns it as its ``error`` half so every
    existing ``(review, error)`` unpacking keeps working, while callers
    that care can tell it apart from a real failure with
    ``isinstance`` — it is a *str* because these messages are also
    printed/JSON-encoded verbatim by the CLI.
    """


# ------------------------------------------------------------
# Batch .deb installation
# ------------------------------------------------------------

class DebInstallReview:
    def __init__(
        self,
        temporary_directory,
        original_paths,
        staged_paths,
        hashes,
        simulation,
        summary,
        package_records=None,
        plan=None,
    ):
        self._temporary_directory = temporary_directory
        self.original_paths = original_paths
        self.staged_paths = staged_paths
        self.hashes = hashes
        self.simulation = simulation
        self.summary = summary
        # F13/U10: structured per-package facts (fields, maintainer
        # scripts, setuid files, /etc and /etc/apt paths, systemd units)
        # consumed by the structured review dialog.
        self.package_records = list(package_records or [])
        # P1-C: the confirmed install plan — reviewed package identities
        # plus the reviewed simulation's install/upgrade and removal sets.
        # The helper re-simulates against the root-owned copies and
        # refuses on drift, so consent is bound at the privileged boundary.
        self.plan = plan
        self._closed = False

    @property
    def all_warnings(self):
        """Flattened security warnings across every staged package."""
        warnings = []
        for record in self.package_records:
            for warning in record.get("warnings", []):
                warnings.append(f"{record.get('name', '?')}: {warning}")
        return warnings

    def close(self):
        if self._closed:
            return
        self._temporary_directory.cleanup()
        self._closed = True

    def ensure_staged(self):
        """Re-create any staged copy that disappeared before installation.

        The review exists to bind the install to exact reviewed bytes. That
        guarantee survives a vanished staging file as long as the *original*
        file still hashes to the reviewed value, so the copy is simply made
        again from those bytes. If the original changed, the review is no
        longer valid and installation is refused rather than silently
        proceeding with different content.
        """
        missing = [
            index
            for index, path in enumerate(self.staged_paths)
            if not Path(path).is_file()
        ]
        if not missing:
            return

        for index in missing:
            original = self.original_paths[index]
            expected = self.hashes[index]
            digest = hashlib.sha256()
            try:
                source_fd = os.open(
                    original, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                )
                with os.fdopen(source_fd, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise OSError("The selected file is no longer a regular file.")
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
            except OSError as error:
                raise OSError(
                    f"The reviewed copy of {Path(original).name} is gone and the "
                    f"original could not be re-read ({error}). Review the file "
                    "again."
                ) from error

            if digest.hexdigest() != expected:
                raise OSError(
                    f"The reviewed copy of {Path(original).name} is gone and the "
                    "original file has changed since the review. Review the "
                    "file again."
                )

            destination = Path(self.staged_paths[index])
            destination.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            destination_fd = os.open(destination, flags, 0o400)
            try:
                copy_fd = os.open(
                    original, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                )
                with os.fdopen(copy_fd, "rb") as source, os.fdopen(
                    destination_fd, "wb"
                ) as output:
                    destination_fd = None
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(chunk)
            finally:
                if destination_fd is not None:
                    os.close(destination_fd)

        _log_action(
            f"DEB_REVIEW_RESTAGED count={len(missing)}"
        )

    def trash_unchanged_sources(self):
        results = []
        for path, expected_hash in zip(self.original_paths, self.hashes, strict=True):
            digest = hashlib.sha256()
            try:
                source_fd = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                )
                with os.fdopen(source_fd, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise OSError("The selected file is no longer a regular file.")
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
            except OSError as error:
                results.append(
                    f"Source file kept because it could not be safely checked: "
                    f"{path} ({error})"
                )
                continue

            if digest.hexdigest() != expected_hash:
                results.append(
                    f"Source file kept because it changed after review: {path}"
                )
                continue

            result = _maybe_delete_source_file(path, True, "")
            if "Moved installation file to Trash" in result:
                results.append(f"Moved to Trash: {Path(path).name}")
            else:
                results.append(f"{Path(path).name}: {result}")
        return "\n".join(results)


def _deb_review_scratch_dir():
    """Private scratch space for staged .deb reviews.

    Deliberately not /tmp: system-wide tmpfiles cleaners can remove a staging
    directory between the review dialog and the install, which turned a valid
    review into a spurious "no such file" failure. The per-user cache is only
    ever touched by this user.

    Uses :func:`appector.paths.cache_dir` so XDG_CACHE_HOME is honoured and
    the legacy cache directory is only reused while it still exists.
    """
    root = cache_dir() / "deb-review"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    home = Path.home().resolve()
    if root.is_symlink() or not root.resolve().is_relative_to(home):
        raise OSError(
            f"Package-review scratch directory is outside the home folder: {root}"
        )
    os.chmod(root, 0o700)
    return root



# ---------------------------------------------------------------------------
# Structured review facts (F13/U10)
# ---------------------------------------------------------------------------

# Members of a .deb's control archive that run with root privileges or
# otherwise change system behaviour beyond unpacking files.
MAINTAINER_SCRIPT_NAMES = (
    "preinst", "postinst", "prerm", "postrm", "config", "triggers",
)

_REVIEW_CONTENTS_TIMEOUT = 60


def _dpkg_deb_control_members(dpkg_deb, path, timeout=_REVIEW_CONTENTS_TIMEOUT):
    """Names of the control-archive members (./postinst, ./conffiles, ...)."""
    import subprocess as _subprocess

    try:
        control_tar = _subprocess.run(
            [dpkg_deb, "--ctrl-tarfile", str(path)],
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, _subprocess.TimeoutExpired):
        return []
    if control_tar.returncode != 0:
        return []
    try:
        listing = _subprocess.run(
            ["tar", "-t"],
            input=control_tar.stdout,
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, _subprocess.TimeoutExpired):
        return []
    if listing.returncode != 0:
        return []
    members = []
    for line in listing.stdout.decode("utf-8", errors="replace").splitlines():
        name = line.strip().lstrip("./").strip()
        if name:
            members.append(name)
    return members


def _dpkg_deb_contents(dpkg_deb, path, timeout=_REVIEW_CONTENTS_TIMEOUT):
    """(mode, path) pairs of the data archive, from `dpkg-deb --contents`."""
    try:
        result = subprocess.run(
            [dpkg_deb, "--contents", str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    entries = []
    # Lines look like:
    # -rwsr-xr-x root/root 123 2024-01-01 00:00 ./usr/bin/tool
    for line in result.stdout.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6 or not line.startswith("-"):
            continue
        mode = parts[0]
        entry_path = parts[5].strip()
        if entry_path.startswith("./"):
            entry_path = entry_path[2:]
        entries.append((mode, entry_path))
    return entries


def _security_findings(modes_and_paths):
    """Security-relevant facts about a package's data files (F13)."""
    setuid_files = []
    etc_files = []
    apt_config_files = []
    systemd_units = []
    for mode, entry_path in modes_and_paths:
        if entry_path.endswith("/"):
            continue
        permissions = mode[1:10]
        if "s" in permissions or "S" in permissions:
            setuid_files.append(entry_path)
        if entry_path.startswith("etc/") and not entry_path.endswith("/"):
            etc_files.append(entry_path)
            if entry_path.startswith("etc/apt/"):
                apt_config_files.append(entry_path)
        if entry_path.startswith("lib/systemd/system/") or entry_path.startswith(
            "usr/lib/systemd/system/"
        ):
            systemd_units.append(entry_path)

    warnings = []
    if setuid_files:
        warnings.append(
            "Installs setuid/setgid programs (run with elevated privileges "
            "regardless of who starts them): " + ", ".join(setuid_files[:10])
        )
    if apt_config_files:
        warnings.append(
            "Adds files under /etc/apt (package sources, preferences or "
            "authentication could be altered): " + ", ".join(apt_config_files[:10])
        )
    if etc_files and len(etc_files) > 10:
        warnings.append(
            f"Adds {len(etc_files)} configuration files under /etc."
        )
    if systemd_units:
        warnings.append(
            "Installs systemd units (background services or timers will be "
            "registered): " + ", ".join(systemd_units[:10])
        )
    return {
        "setuid_files": setuid_files,
        "etc_files": etc_files,
        "apt_config_files": apt_config_files,
        "systemd_units": systemd_units,
        "warnings": warnings,
    }


def _installed_package_record(dpkg_query, package_name):
    """dpkg's ``(status, version, architecture)`` for a package, or None.

    None covers every "cannot tell" case — not installed, dpkg's odd
    output, a multi-arch name matching several records — and always
    means "fall through to the full review", never "block".
    """
    status, record = _run_command_raw(
        [
            dpkg_query,
            "-W",
            "-f=${Status}\t${Version}\t${Architecture}\n",
            "--",
            package_name,
        ],
        timeout=20,
        env_overrides={"LC_ALL": "C"},
    )
    if status != 0 or not record:
        return None
    fields = record.strip().split("\t")
    if len(fields) != 3:
        return None
    return tuple(fields)


def _already_installed_notice(dpkg_deb, originals):
    """``AlreadyInstalledMessage`` when *every* package is already at
    this exact version, else None.

    Reinstalling the version already on the system is a no-op: apt
    would print "0 upgraded, 0 newly installed" after the whole
    staging, hashing, security scan and simulation anyway. This check
    runs *before* all of that — it reads only the original files and
    dpkg's database — and any doubt (unreadable control, no dpkg-query,
    another architecture, a different installed version) returns None
    so the full review runs exactly as before.
    """
    dpkg_query = shutil.which("dpkg-query")
    if not dpkg_query:
        return None

    matched = []
    try:
        for source in originals:
            control_status, control = _run_command_raw(
                [dpkg_deb, "--field", str(source)],
                timeout=60,
                env_overrides={"LC_ALL": "C"},
            )
            if control_status != 0:
                return None
            metadata = Parser().parsestr(control)
            name = metadata.get("Package", "").strip()
            version = metadata.get("Version", "").strip()
            architecture = metadata.get("Architecture", "").strip()
            if not name or not version or not architecture:
                return None
            record = _installed_package_record(dpkg_query, name)
            if record is None:
                return None
            installed_status, installed_version, installed_arch = record
            if (
                installed_status != "install ok installed"
                or installed_version != version
                or installed_arch != architecture
            ):
                return None
            matched.append(f"{name} {version} ({architecture})")
    except OSError:
        return None

    if not matched:
        return None
    if len(matched) == 1:
        text = (
            f"{matched[0]} is already installed on this system.\n\n"
            "The selected file is that exact version, so there is "
            "nothing to install."
        )
    else:
        text = (
            "Every selected package is already installed at this "
            "version:\n\n• "
            + "\n• ".join(matched)
            + "\n\nThere is nothing to install."
        )
    return AlreadyInstalledMessage(text)


def review_deb_batch(paths):
    """Stage local packages, inspect metadata and simulate their APT transaction."""
    if not paths:
        return None, "No .deb files selected."

    originals = []
    seen = set()
    for path in paths:
        source = Path(path).expanduser()
        if source.suffix.lower() != ".deb":
            return None, f"Selected file is not a .deb package: {path}"
        source = source.absolute()
        if str(source) not in seen:
            seen.add(str(source))
            originals.append(source)

    if not originals:
        return None, "No valid .deb files selected."

    dpkg_deb = shutil.which("dpkg-deb")
    dpkg = shutil.which("dpkg")
    apt_get = shutil.which("apt-get")
    if not dpkg_deb or not dpkg or not apt_get:
        return None, "dpkg-deb, dpkg, and apt-get are required to review local packages."

    # Same-version reinstall: inform the user instead of staging,
    # hashing, scanning and simulating — apt would make no change
    # after all of it. Any doubt falls through to the full review.
    notice = _already_installed_notice(dpkg_deb, originals)
    if notice is not None:
        return None, notice

    try:
        temporary_directory = tempfile.TemporaryDirectory(
            prefix="appector-deb-review-",
            dir=_deb_review_scratch_dir(),
        )
    except OSError as error:
        return None, f"Could not create private package-review storage: {error}"
    staged_paths = []
    hashes = []
    package_summaries = []
    package_records = []

    def fail(message):
        temporary_directory.cleanup()
        return None, message

    architecture_status, host_architecture = _run_command_raw(
        [dpkg, "--print-architecture"],
        timeout=30,
        env_overrides={"LC_ALL": "C"},
    )
    if architecture_status != 0 or not host_architecture:
        return fail(f"Could not determine the system architecture: {host_architecture}")
    host_architecture = host_architecture.splitlines()[0].strip()

    for index, source in enumerate(originals):
        source_fd = None
        staged_fd = None
        try:
            source_fd = os.open(
                source,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            staged_path = Path(temporary_directory.name) / f"{index:04d}-{source.name}"
            staged_fd = os.open(
                staged_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            digest = hashlib.sha256()
            with os.fdopen(source_fd, "rb") as source_file:
                source_fd = None
                with os.fdopen(staged_fd, "wb") as staged_file:
                    staged_fd = None
                    source_mode = os.fstat(source_file.fileno()).st_mode
                    if not stat.S_ISREG(source_mode):
                        return fail(f"Selected package is not a regular file: {source}")
                    for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                        digest.update(chunk)
                        staged_file.write(chunk)
        except OSError as error:
            for descriptor in (source_fd, staged_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
            return fail(f"Could not safely copy selected package {source}: {error}")

        metadata_status, control = _run_command_raw(
            [dpkg_deb, "--field", str(staged_path)],
            timeout=60,
            env_overrides={"LC_ALL": "C"},
        )
        if metadata_status != 0:
            return fail(f"Could not read Debian package metadata for {source.name}:\n{control}")

        metadata = Parser().parsestr(control)
        package_name = metadata.get("Package", "").strip()
        version = metadata.get("Version", "").strip()
        architecture = metadata.get("Architecture", "").strip()
        if not package_name or not version or not architecture:
            return fail(
                f"Package metadata is missing Package, Version, or Architecture: "
                f"{source.name}"
            )
        if architecture not in {"all", host_architecture}:
            return fail(
                f"{source.name} is for architecture {architecture}, but this "
                f"system is {host_architecture}."
            )

        staged_paths.append(staged_path)
        hashes.append(digest.hexdigest())
        control_members = _dpkg_deb_control_members(dpkg_deb, staged_path)
        maintainer_scripts = sorted(
            name for name in control_members
            if name in MAINTAINER_SCRIPT_NAMES or name.startswith("triggers")
        )
        conffiles = []
        if "conffiles" in control_members:
            try:
                conf_status, conf_listing = _run_command_raw(
                    [dpkg_deb, "--info", str(staged_path), "conffiles"],
                    timeout=30,
                    env_overrides={"LC_ALL": "C"},
                )
                if conf_status == 0:
                    conffiles = [
                        line.strip().lstrip("/")
                        for line in conf_listing.splitlines()
                        if line.strip() and not line.startswith(" ")
                    ]
            except OSError:
                conffiles = []
        findings = _security_findings(
            _dpkg_deb_contents(dpkg_deb, staged_path)
        )
        fields = (
            ("Package", package_name),
            ("Version", version),
            ("Architecture", architecture),
            ("Maintainer", metadata.get("Maintainer", "Not specified").strip()),
            ("Depends", metadata.get("Depends", "Not specified").strip()),
            ("Pre-Depends", metadata.get("Pre-Depends", "Not specified").strip()),
            ("Recommends", metadata.get("Recommends", "Not specified").strip()),
        )
        package_summary = "\n".join(f"{label}: {value}" for label, value in fields)
        description = metadata.get("Description", "").strip().splitlines()
        if description:
            package_summary += "\nDescription: " + description[0][:400]
        try:
            staged_size = staged_path.stat().st_size
        except OSError as error:
            return fail(f"Could not inspect staged package {source.name}: {error}")
        package_summary += (
            f"\nFile size: {staged_size} bytes"
            f"\nSHA-256: {digest.hexdigest()}"
        )
        record = {
            "filename": source.name,
            "name": package_name,
            "version": version,
            "architecture": architecture,
            "maintainer": metadata.get("Maintainer", "Not specified").strip(),
            "description": (description[0] if description else ""),
            "depends": metadata.get("Depends", "").strip(),
            "pre_depends": metadata.get("Pre-Depends", "").strip(),
            "recommends": metadata.get("Recommends", "").strip(),
            "size": staged_size,
            "sha256": digest.hexdigest(),
            "maintainer_scripts": maintainer_scripts,
            "conffiles": conffiles,
            **findings,
        }
        if maintainer_scripts:
            record["warnings"].insert(
                0,
                "Contains maintainer scripts that run as root during install or "
                "removal: " + ", ".join(maintainer_scripts),
            )
        package_records.append(record)
        package_summaries.append(package_summary)
        try:
            os.chmod(staged_path, 0o400)
        except OSError as error:
            return fail(
                f"Could not protect staged package {source.name} from normal "
                f"writes: {error}"
            )

    simulation_status, simulation = _run_command_raw(
        [
            apt_get,
            "--simulate",
            "install",
            *(str(path) for path in staged_paths),
        ],
        timeout=120,
        env_overrides={"LC_ALL": "C"},
    )
    if simulation_status != 0:
        return fail(
            "APT could not produce a transaction preview. Installation is blocked "
            "until a preview can be shown:\n" + simulation
        )

    # P1-C: bind the reviewed transaction into a plan — the reviewed
    # package identities plus the install/upgrade and removal sets parsed
    # from the simulation the user is about to confirm. The helper
    # re-simulates against the root-owned copies and refuses on drift.
    install_plan = Plan(
        action="install-deb",
        package_ids=sorted({record["name"] for record in package_records}),
        removed_preview=sorted(
            _parse_apt_simulation_removed_packages(simulation)
        ),
        effects=sorted(_parse_apt_simulation_install_set(simulation)),
    )

    summary = (
        "\n\n".join(package_summaries)
        + "\n\nAPT transaction simulation (no changes made):\n"
        + (simulation[:12000] or "APT reported no transaction details.")
    )
    if len(simulation) > 12000:
        summary += "\n\n[APT output truncated for display.]"

    return (
        DebInstallReview(
            temporary_directory,
            [str(path) for path in originals],
            staged_paths,
            hashes,
            simulation,
            summary,
            package_records,
            install_plan,
        ),
        "",
    )


def install_deb_batch(
    paths,
    output_callback=None,
    delete_source=False,
    review=None,
):
    """
    Installs multiple local .deb files using one apt-get transaction.

    Returns:
        success: bool
        message: str
    """

    if not paths:
        return False, "No .deb files selected."

    if review is None:
        return False, "A package metadata and transaction review is required."

    staged_paths = [Path(path).absolute() for path in paths]
    if staged_paths != [Path(path).absolute() for path in review.staged_paths]:
        return False, "Selected Debian packages no longer match the reviewed files."

    # The staging area can be swept away between the review dialog and this
    # call. Re-create it from the reviewed bytes rather than failing with a
    # bare "no such file"; this refuses if the original has changed, so the
    # review's guarantee is unchanged.
    try:
        review.ensure_staged()
    except OSError as error:
        return False, (
            "The reviewed copy of the selected package is no longer "
            f"available. No package was installed.\n\n{error}"
        )

    for path, expected_hash in zip(staged_paths, review.hashes, strict=True):
        digest = hashlib.sha256()
        package_fd = None
        try:
            package_fd = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(package_fd, "rb") as package_file:
                package_fd = None
                if not stat.S_ISREG(os.fstat(package_file.fileno()).st_mode):
                    return False, (
                        f"Reviewed package is no longer a regular file: "
                        f"{path.name}."
                    )
                for chunk in iter(lambda: package_file.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as error:
            return False, f"Could not verify reviewed package {path.name}: {error}"
        finally:
            if package_fd is not None:
                os.close(package_fd)
        if digest.hexdigest() != expected_hash:
            return False, (
                f"Reviewed package changed before installation: {path.name}. "
                "Review the package again."
            )

    deb_paths = []
    invalid_paths = []
    seen = set()

    for path in paths:
        p = Path(path).expanduser()

        if not p.is_file() or p.suffix.lower() != ".deb":
            invalid_paths.append(str(path))
            continue

        if p in seen:
            continue

        seen.add(p)
        deb_paths.append(p)

    if invalid_paths:
        return False, (
            "The following selected files are not valid .deb packages:\n\n"
            + "\n".join(invalid_paths)
        )

    if not deb_paths:
        return False, "No valid .deb files selected."

    apt_get_command = shutil.which("apt-get") or "/usr/bin/apt-get"
    simulation_status, simulation = _run_command_raw(
        [
            apt_get_command,
            "--simulate",
            "install",
            "--",
            *(str(path) for path in deb_paths),
        ],
        timeout=120,
        env_overrides={"LC_ALL": "C"},
    )
    if simulation_status != 0:
        return False, (
            "APT could not re-check the transaction after confirmation. "
            "No package was installed:\n" + simulation
        )
    if simulation != review.simulation:
        return False, (
            "The APT transaction changed after you reviewed it. No package was "
            "installed; select the files again to review the updated plan."
        )

    # Re-hash after the second simulation: the staged files could have been
    # swapped between the first hash check and the simulation above. Checking
    # again here closes the window before the privileged install runs.
    for path, expected_hash in zip(staged_paths, review.hashes, strict=True):
        digest = hashlib.sha256()
        package_fd = None
        try:
            package_fd = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(package_fd, "rb") as package_file:
                package_fd = None
                if not stat.S_ISREG(os.fstat(package_file.fileno()).st_mode):
                    return False, (
                        "Reviewed package is no longer a regular file: "
                        f"{path.name}."
                    )
                for chunk in iter(lambda: package_file.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as error:
            return False, f"Could not verify reviewed package {path.name}: {error}"
        finally:
            if package_fd is not None:
                os.close(package_fd)
        if digest.hexdigest() != expected_hash:
            return False, (
                f"Reviewed package changed before installation: {path.name}. "
                "Review the package again."
            )

    # S1: the privileged install runs through the helper, which copies
    # each reviewed file into root-owned staging *while hashing it* and
    # installs only the copies — root never opens a user-writable path
    # after verification.
    helper_files = [
        {"path": str(path), "sha256": expected_hash}
        for path, expected_hash in zip(staged_paths, review.hashes, strict=True)
    ]

    _log_action(
        "DEB_BATCH_INSTALL_START helper=install-deb "
        f"files={len(helper_files)}"
    )

    try:
        # P1-C: the plan travels with the files so the helper can bind the
        # privileged run to the transaction the user confirmed.
        result = helper_client.install_deb(
            helper_files, plan=review.plan, output_callback=output_callback
        )
    except HelperUnavailable as error:
        return False, f"{error}"
    except OSError as error:
        return False, f"Could not start the privileged installer: {error}"

    success = result.ok
    message = result.message or ("Installed." if success else "Installation failed.")

    if success:
        if delete_source:
            results = review.trash_unchanged_sources()
            if results:
                message += "\n\n" + results

        _log_action(f"DEB_BATCH_INSTALL_SUCCESS count={len(deb_paths)}")
    else:
        _log_action(f"DEB_BATCH_INSTALL_FAILED error={message}")

    return success, message
