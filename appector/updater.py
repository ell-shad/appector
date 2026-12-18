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

# Hosts a release-asset download may touch (roadmap 5.1b): the listing
# host, plus the CDN hosts GitHub redirects to while fetching the file.
# ``_validated_asset`` keeps the *listing* on github.com only, because
# that is where browser_download_url always points; the 5.3 downloader
# enforces this list on every redirect hop.
DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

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


# The release metadata is parsed before anything is decided from it, so
# bound it first: a hostile or broken endpoint must not be able to feed
# an arbitrarily large payload into the JSON parser (R4 §5.5, R1 §7.2).
MAX_RELEASE_METADATA_BYTES = 1024 * 1024

# Only these asset names are ever handed back. GitHub also attaches
# auto-generated source archives (appector-vX.Y.Z.tar.gz and friends),
# whose URLs live under /archive/ and must never look downloadable.
_ASSET_NAME_RE = re.compile(
    r"^(?:SHA256SUMS|SHA256SUMS\.asc"
    r"|appector_[0-9][A-Za-z0-9.+:~-]*_all\.deb)$"
)


def _validated_asset(asset, tag_name):
    """Return the asset as a safe download descriptor, or ``None``.

    Strict by construction (R2 §4.3 step 2, R3 §6.4): https only,
    ``github.com`` only, no credentials/query/fragment, and the path
    must be *exactly* ``/<repo>/releases/download/<tag>/<the asset's
    own name>``. A URL pointing anywhere else — an off-host target, a
    different repository, a traversal — is dropped before any caller
    can fetch it; if the package asset itself fails this, later steps
    find no installable asset and fail closed.

    ``objects.githubusercontent.com`` is deliberately not accepted here:
    it only ever appears as a *redirect target* during the download,
    whose host allowlist is ``DOWNLOAD_HOSTS`` (enforced by the 5.3
    downloader).
    """
    if not isinstance(asset, dict):
        return None
    name = asset.get("name")
    url = asset.get("browser_download_url")
    if not isinstance(name, str) or not _ASSET_NAME_RE.fullmatch(name):
        return None
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    expected_path = (
        f"/{RELEASE_REPOSITORY}/releases/download/{tag_name}/{name}"
    )
    if (
        parts.scheme != "https"
        or parts.hostname != "github.com"
        or parts.username is not None
        or parts.password is not None
        or parts.path != expected_path
        or parts.query
        or parts.fragment
    ):
        return None
    size = asset.get("size")
    digest = asset.get("digest")
    return {
        "name": name,
        "url": url,
        "size": size if type(size) is int and size >= 0 else None,
        "digest": digest if type(digest) is str else None,
    }


def check_for_update(current_version, etag=None):
    """Fetch metadata for the latest **full** release and compare versions.

    Pre-release policy (R2 §4.3 step 5), made explicit: only full
    releases are ever offered. That follows from using the
    ``/releases/latest`` endpoint — GitHub excludes drafts and
    pre-releases from it — and is defended below: a draft or pre-release
    arriving from that endpoint is an invariant violation and raises
    instead of being offered.

    ``etag`` (from a previous result's ``etag`` field) makes the request
    conditional: GitHub answers 304 when nothing changed, and the result
    is ``{"not_modified": True, "etag": ...}`` so the caller can keep
    its cached metadata without re-downloading it. Background checks
    pass the cached etag to stay inside GitHub's unauthenticated
    60 requests/hour limit by construction; the interactive check omits
    it because the user asked for a fresh answer.

    The result carries ``version``, ``url``, ``available``, ``etag``
    and ``assets`` — the release's downloadable
    ``appector_<version>_all.deb`` / ``SHA256SUMS`` / ``SHA256SUMS.asc``
    entries after strict URL validation.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Appector-update-checker",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = Request(LATEST_RELEASE_URL, headers=headers)

    # S310: only the fixed https:// GitHub API endpoint is ever opened;
    # the check makes that explicit instead of relying on the constant.
    if urlsplit(LATEST_RELEASE_URL).scheme != "https":
        raise RuntimeError("Refusing to check updates over a non-HTTPS URL.")

    received_etag = None
    try:
        # S310: the URL is the module constant checked above (https only).
        with urlopen(request, timeout=10) as response:  # noqa: S310
            response_headers = getattr(response, "headers", None)
            if response_headers is not None:
                declared = response_headers.get("Content-Length")
                try:
                    if declared is not None and int(declared) > MAX_RELEASE_METADATA_BYTES:
                        raise RuntimeError(
                            "GitHub returned an oversized update response."
                        )
                except ValueError:
                    # A nonsensical Content-Length is not trusted as a
                    # size claim either; the bounded read below is the
                    # authority.
                    pass
                received_etag = response_headers.get("ETag")
            body = response.read(MAX_RELEASE_METADATA_BYTES + 1)
            if len(body) > MAX_RELEASE_METADATA_BYTES:
                raise RuntimeError(
                    "GitHub returned an oversized update response."
                )
            release = json.loads(body)
    except HTTPError as error:
        if error.code == 304:
            # The cached metadata is still current; nothing to reparse.
            return {"not_modified": True, "etag": etag or ""}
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

    # The endpoint excludes them; refuse them anyway rather than ever
    # offering a build that must not reach the stable channel.
    if release.get("prerelease") or release.get("draft"):
        raise RuntimeError(
            "GitHub returned a draft or pre-release from the stable "
            "release endpoint."
        )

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

    raw_assets = release.get("assets", [])
    if not isinstance(raw_assets, list):
        raise RuntimeError("GitHub returned an invalid release response.")
    assets = []
    for raw_asset in raw_assets:
        validated = _validated_asset(raw_asset, tag_name)
        if validated is not None:
            assets.append(validated)

    return {
        "version": tag_name.removeprefix("v"),
        "url": html_url,
        "available": _is_newer(tag_name, current_version),
        "etag": received_etag,
        "assets": assets,
        "not_modified": False,
    }
