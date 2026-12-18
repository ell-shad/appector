import json
import logging
import re
import subprocess
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .models import compare_debian_versions


logger = logging.getLogger(__name__)

RELEASE_REPOSITORY = "ell-shad/appector"
LATEST_RELEASE_URL = (
    f"https://api.github.com/repos/{RELEASE_REPOSITORY}/releases/latest"
)

# The archive public key shipped inside the package (roadmap 5.1a), in
# the binary format gpgv reads. It is the same key that signs the APT
# repository metadata and (since 5.1a) SHA256SUMS on the release page,
# so one rotation covers all three.
ARCHIVE_KEYRING = "/usr/share/keyrings/appector-archive-keyring.gpg"

# Outcomes of verify_checksum_signature.
VERIFY_OK = "ok"  # signature valid under the shipped keyring
VERIFY_FAILED = "failed"  # gpgv ran and the signature did not verify
VERIFY_UNAVAILABLE = "unavailable"  # no gpgv / no keyring: manual fallback

_RELEASE_PAGE_HINT = (
    "Verify SHA256SUMS.asc manually on the release page instead: "
    f"https://github.com/{RELEASE_REPOSITORY}/releases"
)


def verify_checksum_signature(sums_path, signature_path, keyring=ARCHIVE_KEYRING):
    """Verify the detached signature over a checksum manifest with gpgv.

    Returns ``(status, message)`` where status is one of the
    ``VERIFY_*`` constants:

    - ``VERIFY_OK``: gpgv confirmed the signature under the shipped
      archive keyring.
    - ``VERIFY_FAILED``: gpgv ran and the signature did **not** verify
      (or verification itself broke) — fail closed, never install.
    - ``VERIFY_UNAVAILABLE``: gpgv or the keyring is missing (a source
      checkout, a stripped-down system). The caller falls back to the
      release-page instructions in the message rather than pretending
      the payload was verified (R2 §4.3 step 3, R1 SC-1).
    """
    if not Path(keyring).is_file():
        return (
            VERIFY_UNAVAILABLE,
            "The Appector archive keyring is not installed, so the "
            "checksum manifest cannot be verified automatically. "
            + _RELEASE_PAGE_HINT,
        )
    try:
        # Fixed argv; gpgv is resolved from PATH like every other tool
        # the suite shells out to.
        result = subprocess.run(
            [
                "gpgv",
                "--keyring",
                str(keyring),
                str(signature_path),
                str(sums_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError:
        return (
            VERIFY_UNAVAILABLE,
            "gpgv is not installed, so the checksum manifest cannot be "
            "verified automatically. " + _RELEASE_PAGE_HINT,
        )
    except subprocess.TimeoutExpired:
        return (
            VERIFY_FAILED,
            "Verifying the checksum manifest's signature timed out; "
            "nothing will be installed without a valid signature.",
        )
    except OSError as error:
        return (
            VERIFY_FAILED,
            f"Could not run gpgv to verify the checksum manifest: {error}. "
            "Nothing will be installed without a valid signature.",
        )
    if result.returncode != 0:
        detail = next(
            (
                line.strip()
                for line in (result.stderr or "").splitlines()
                if line.strip()
            ),
            f"gpgv exited with status {result.returncode}",
        )
        return (
            VERIFY_FAILED,
            "The checksum manifest's signature did not verify: "
            f"{detail}. Nothing will be installed without a valid signature.",
        )
    return (
        VERIFY_OK,
        "The checksum manifest's signature verified against the shipped "
        "Appector archive keyring.",
    )


def _debian_version(version):
    version = version.strip()
    if version.startswith("v"):
        version = version[1:]
    if not re.fullmatch(r"[0-9][A-Za-z0-9.+:~\-]*", version):
        raise ValueError("GitHub release version is not a valid Debian package version.")
    try:
        result = subprocess.run(
            ["dpkg", "--validate-version", version],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except FileNotFoundError:
        # dpkg is the authority when it exists, but update checks must still
        # work on hosts without it (a source checkout, a non-Debian machine).
        # The shape check above is the only gate then, so say which one ran.
        logger.warning(
            "dpkg is not available; validating the release version by shape only."
        )
        return version
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Could not validate the release version: {error}") from error
    if result.returncode != 0:
        raise ValueError("GitHub release version is not a valid Debian package version.")
    return version


def _is_newer(latest, current):
    latest_version = _debian_version(latest)
    current_version = _debian_version(current)
    try:
        result = subprocess.run(
            ["dpkg", "--compare-versions", latest_version, "gt", current_version],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except FileNotFoundError:
        # The in-tree comparator follows dpkg's algorithm, so a missing dpkg
        # degrades ordering to that implementation instead of failing the
        # check.
        logger.warning(
            "dpkg is not available; comparing release versions in-process."
        )
        return compare_debian_versions(latest_version, current_version) > 0
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Could not compare Debian package versions: {error}") from error
    if result.returncode not in (0, 1):
        raise RuntimeError("dpkg could not compare the application versions.")
    return result.returncode == 0


def check_for_update(current_version):
    request = Request(
        LATEST_RELEASE_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Appector-update-checker",
        },
    )

    # S310: only the fixed https:// GitHub API endpoint is ever opened;
    # the check makes that explicit instead of relying on the constant.
    if urlsplit(LATEST_RELEASE_URL).scheme != "https":
        raise RuntimeError("Refusing to check updates over a non-HTTPS URL.")

    try:
        # S310: the URL is the module constant checked above (https only).
        with urlopen(request, timeout=10) as response:  # noqa: S310
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            raise RuntimeError(
                "GitHub has no published stable release yet, or the public "
                "release repository is unavailable."
            ) from error
        raise RuntimeError(
            f"GitHub returned HTTP {error.code} while checking for updates."
        ) from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(f"Could not reach GitHub to check for updates: {error}") from error
    except json.JSONDecodeError as error:
        raise RuntimeError("GitHub returned an invalid update response.") from error

    if not isinstance(release, dict):
        raise RuntimeError("GitHub returned an invalid release response.")

    tag_name = release.get("tag_name")
    html_url = release.get("html_url")
    if not isinstance(tag_name, str) or not isinstance(html_url, str):
        raise RuntimeError("The latest GitHub release is missing its tag or URL.")

    parsed_url = urlsplit(html_url)
    expected_path = f"/{RELEASE_REPOSITORY}/releases/tag/"
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "github.com"
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.path != expected_path + tag_name
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise RuntimeError("GitHub returned an unsafe or unexpected release URL.")

    return {
        "version": tag_name.removeprefix("v"),
        "url": html_url,
        "available": _is_newer(tag_name, current_version),
    }
