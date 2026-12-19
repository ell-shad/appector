import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from email.parser import Parser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
)

from . import paths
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

# The release notes carried in the metadata are shown as an excerpt
# before an install, never in full: the consent dialog has to stay
# readable no matter how long the changelog entry is.
MAX_RELEASE_NOTES_CHARS = 4000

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

    The result carries ``version``, ``tag``, ``url``, ``available``,
    ``etag``, ``notes`` (an excerpt of the release description, shown
    before an install) and ``assets`` — the release's downloadable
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

    # The changelog entry travels with the offer so the install consent
    # can show what is being installed (roadmap 5.3 step 4) — bounded,
    # because it is attacker-influenced text like the rest of the payload.
    notes = release.get("body")
    if not isinstance(notes, str):
        notes = ""
    if len(notes) > MAX_RELEASE_NOTES_CHARS:
        notes = notes[:MAX_RELEASE_NOTES_CHARS] + "…"

    return {
        "version": tag_name.removeprefix("v"),
        "tag": tag_name,
        "url": html_url,
        "available": _is_newer(tag_name, current_version),
        "etag": received_etag,
        "assets": assets,
        "notes": notes,
        "not_modified": False,
    }


# ---------------------------------------------------------------------------
# The signed APT repository path (roadmap 5.2)
# ---------------------------------------------------------------------------

# Markers that identify the project's own APT source inside a
# *configured* (uncommented) sources line: the repository URI and the
# keyring the source must be signed with. Either one means apt verifies
# this source with the archive key — the trust anchor for the whole
# path, so no new privileged code is needed (R2 option B, R4 §5.2).
APT_REPOSITORY_MARKERS = (
    "ell-shad.github.io/appector",
    "appector-archive-keyring",
)

# Root of the apt configuration, overridable in tests.
_APT_ROOT = Path("/etc/apt")


def _apt_source_configured():
    """Whether the signed Appector APT source is configured on this host.

    Scans ``sources.list`` and every file in ``sources.list.d`` (both
    one-line ``.list`` and deb822 ``.sources`` formats) for a live line
    naming the repository or its keyring. A commented-out or removed
    source must not count: without it apt would never verify the upgrade
    path we are about to offer.
    """
    paths = [_APT_ROOT / "sources.list"]
    sources_dir = _APT_ROOT / "sources.list.d"
    try:
        if sources_dir.is_dir():
            paths.extend(
                sorted(path for path in sources_dir.iterdir() if path.is_file())
            )
    except OSError:
        return False
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if any(marker in stripped for marker in APT_REPOSITORY_MARKERS):
                return True
    return False


def _parse_apt_policy(output):
    """Parse ``apt-cache policy appector`` into a small dict.

    Returns ``{installed, candidate, from_repo}`` where ``from_repo``
    says whether the *candidate's* version-table entry names our own
    repository: a candidate offered by some other source does not make
    this path available, because the signed repo is the trust anchor.
    """
    installed = None
    candidate = None
    current_version = None
    from_repo = False
    for line in output.splitlines():
        match = re.match(r"^\s*Installed:\s*(\S+)\s*$", line)
        if match:
            installed = None if match.group(1) == "(none)" else match.group(1)
            continue
        match = re.match(r"^\s*Candidate:\s*(\S+)\s*$", line)
        if match:
            candidate = None if match.group(1) == "(none)" else match.group(1)
            continue
        # Version-table entries are "<version> <pin>" (the installed
        # one optionally marked with asterisks). Origin lines carry a
        # URI after the pin and never match this shape.
        match = re.match(r"^\s*\*{0,3}\s*(\S+)\s+\d+\s*$", line)
        if match:
            current_version = match.group(1)
            continue
        if (
            candidate
            and current_version == candidate
            and any(marker in line for marker in APT_REPOSITORY_MARKERS)
        ):
            from_repo = True
    return {
        "installed": installed,
        "candidate": candidate,
        "from_repo": from_repo,
    }


def detect_apt_self_update():
    """Detect a newer Appector from the signed APT repository (roadmap 5.2).

    Purely local — dpkg status plus the cached package lists, no network
    and no polkit — because the trust anchor is apt's own GPG
    verification of the configured source. A positive result is routed
    by the caller through the existing ``apt-upgrade`` helper action, so
    this adds zero privileged code.

    Returns ``None`` when the question cannot be answered here (apt is
    missing, the Appector source is not configured, or Appector is not
    installed as a .deb), else a dict with ``available``, ``installed``
    and ``candidate``. Never raises: a detection failure in a background
    timer must degrade to "no answer", not to a crash.
    """
    if shutil.which("apt-cache") is None:
        return None
    if not _apt_source_configured():
        return None
    try:
        result = subprocess.run(
            ["apt-cache", "policy", "appector"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    parsed = _parse_apt_policy(result.stdout)
    installed = parsed["installed"]
    candidate = parsed["candidate"]
    if installed is None:
        # Not installed as a .deb (source checkout, AppImage, …): apt
        # has nothing to upgrade in place.
        return None
    try:
        newer = candidate is not None and _is_newer(candidate, installed)
    except (ValueError, RuntimeError):
        # An uncomparable version pair means no trustworthy answer.
        return None
    return {
        "available": bool(newer and parsed["from_repo"]),
        "installed": installed,
        "candidate": candidate,
    }


# ---------------------------------------------------------------------------
# The verified release download (roadmap 5.3)
# ---------------------------------------------------------------------------

# Hard ceiling for one downloaded file. The release .deb is a few hundred
# kilobytes, so this is orders of magnitude of headroom — and it turns a
# hostile or broken endpoint into a bounded read instead of an unbounded
# one (R1).
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024

# Streaming copy chunk size: bounded memory, one progress update each.
_DOWNLOAD_CHUNK_BYTES = 64 * 1024

# urllib applies this per socket operation (connect and every read); the
# wall-clock ceiling below bounds the transfer as a whole.
_DOWNLOAD_SOCKET_TIMEOUT = 30
_DOWNLOAD_OVERALL_SECONDS = 600

class UpdateError(RuntimeError):
    """A user-facing failure on the release-download path."""


class UpdateCancelled(UpdateError):
    """The user cancelled the download."""


class UpdateDownloadError(UpdateError):
    """A release file could not be downloaded (network, size, shape)."""


class UpdateVerificationError(UpdateError):
    """A downloaded file failed verification and was discarded."""


def _download_url_allowed(url):
    """Whether *url* may be fetched as part of a release download.

    https only, on the release host or one of GitHub's asset CDN hosts,
    with no embedded credentials and no fragment. A query string *is*
    allowed: GitHub's redirect to its CDN carries signed query
    parameters, which are exactly the kind of thing an attacker would
    want to strip.
    """
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.hostname in DOWNLOAD_HOSTS
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )


class _AllowlistedRedirect(HTTPRedirectHandler):
    """Refuse every redirect hop that leaves ``DOWNLOAD_HOSTS`` (R2 step 2).

    urllib follows redirects transparently; without this a 302 from the
    release host could hand the download to anywhere on the internet and
    the rest of the verification would be running on attacker-supplied
    bytes from an attacker-supplied place.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _download_url_allowed(newurl):
            parts = urlsplit(newurl)
            raise URLError(
                "Refusing to follow an update download to "
                f"{parts.scheme or 'non-https'}://{parts.netloc or newurl}"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_download(url, timeout):
    """Open a release download with the scheme and host allowlist applied."""
    if not _download_url_allowed(url):
        raise UpdateDownloadError(
            "Refusing to download an update from an unlisted location."
        )
    # S310: https and the host allowlist were checked immediately above.
    opener = build_opener(_AllowlistedRedirect())
    # S310: _download_url_allowed(url) has just required https and a
    # host in DOWNLOAD_HOSTS for this exact URL.
    request = Request(  # noqa: S310
        url,
        headers={
            "User-Agent": "Appector-updater",
            "Accept": "*/*",
        },
    )
    return opener.open(request, timeout=timeout)


def _asset_url_ok(url, name, tag):
    """The exact, unguessable URL an asset must be fetched from.

    Same rule as the listing side (``_validated_asset``): https, this
    repository only, and the path must be *exactly* the release-download
    path for ``tag`` and the asset's own name — so a tag or path
    mismatch (roadmap test) fails before a byte is requested.
    """
    if not isinstance(url, str) or not isinstance(name, str):
        return False
    parts = urlsplit(url)
    expected = f"/{RELEASE_REPOSITORY}/releases/download/{tag}/{name}"
    return (
        parts.scheme == "https"
        and parts.hostname == "github.com"
        and parts.username is None
        and parts.password is None
        and parts.path == expected
        and not parts.query
        and not parts.fragment
    )


def _select_release_assets(assets, version):
    """Pick the release's ``.deb``, ``SHA256SUMS`` and signature by name.

    Names come from the release metadata, never from the tag, and every
    surprise fails closed: a duplicate, a second ``.deb`` built for some
    other version, or a missing manifest means this release is not shaped
    like the one this code knows how to verify (roadmap step 2).
    """
    if not isinstance(assets, (list, tuple)):
        raise UpdateDownloadError(
            "The release has no asset list to download from."
        )
    expected_deb = f"appector_{version}_all.deb"
    mandatory = (expected_deb, "SHA256SUMS")
    picked = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise UpdateDownloadError(
                "The release metadata contains an unreadable asset."
            )
        name = asset.get("name")
        url = asset.get("url")
        if not isinstance(name, str) or not isinstance(url, str):
            raise UpdateDownloadError(
                "The release metadata contains an asset without a name or URL."
            )
        if name.endswith(".deb") and name != expected_deb:
            raise UpdateDownloadError(
                f"The release offers an unexpected package ({name}); "
                "only "
                f"{expected_deb} can be verified against this version."
            )
        if name in picked:
            raise UpdateDownloadError(f"The release lists {name} twice.")
        if name in mandatory or name == "SHA256SUMS.asc":
            picked[name] = asset
    missing = [name for name in mandatory if name not in picked]
    if missing:
        raise UpdateDownloadError(
            "The release is missing "
            + " and ".join(missing)
            + ", so the download cannot be verified."
        )
    return picked


def _prune_updates_dir(directory):
    """Drop leftovers of earlier attempts: partials and superseded files.

    Only regular files with a known name go, and a symlink at a known
    name is left alone — this directory is ours, but "ours" must never
    mean "delete whatever is there".
    """
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.endswith(".part") or _ASSET_NAME_RE.fullmatch(
                entry.name
            ):
                entry.unlink()
        except OSError:
            continue


def _prepare_updates_dir():
    """The private directory downloads are written into, checked by hand.

    ``paths.updates_dir()`` creates it 0700, but a creation that failed
    quietly (or a directory an attacker managed to plant before the
    permissions were fixed) must not become the place a privileged
    install later reads its package from.
    """
    directory = paths.updates_dir()
    try:
        status = directory.lstat()
    except OSError as error:
        raise UpdateDownloadError(
            f"Could not open the update cache: {error}"
        ) from error
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
        raise UpdateDownloadError(
            "The update cache is not a private directory; refusing to "
            "write a downloaded package into it."
        )
    if status.st_mode & 0o077:
        raise UpdateDownloadError(
            "The update cache is readable by other users; refusing to "
            "write a downloaded package into it."
        )
    _prune_updates_dir(directory)
    return directory


def _declared_length(response):
    """The response's Content-Length, or ``None`` when it is unusable."""
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        value = int(headers.get("Content-Length"))
    except (TypeError, ValueError):
        # A missing or nonsensical length is not a size claim; the
        # bounded read below is the authority.
        return None
    return value if value >= 0 else None


def _write_all(descriptor, data):
    """Write *data* completely, handling short writes."""
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("could not write the downloaded file")
        view = view[written:]


def _fetch_asset(asset, directory, *, tag, max_bytes, deadline,
                 cancel=None, progress=None):
    """Stream one release asset into *directory* and return its path.

    The bytes land in a ``mkstemp`` ``.part`` file (O_EXCL, so a planted
    symlink at that name is refused) with mode 0600, and only a complete,
    size-checked download is renamed to its final name. Every failure
    removes the partial file, so an interrupted attempt leaves nothing
    behind but an empty cache directory.
    """
    name = asset["name"]
    url = asset["url"]
    if not _asset_url_ok(url, name, tag):
        raise UpdateDownloadError(
            f"Refusing to download {name} from an unexpected location."
        )
    expected = asset.get("size")
    if type(expected) is int and expected > max_bytes:
        raise UpdateDownloadError(
            f"{name} is {expected} bytes, over the "
            f"{max_bytes // (1024 * 1024)} MiB download limit."
        )

    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".download-", suffix=".part", dir=directory
        )
    except OSError as error:
        raise UpdateDownloadError(
            f"Could not create a file in the update cache: {error}"
        ) from error

    final = directory / name
    complete = False
    try:
        os.fchmod(descriptor, 0o600)
        with _open_download(url, timeout=_DOWNLOAD_SOCKET_TIMEOUT) as response:
            declared = _declared_length(response)
            if declared is not None and declared > max_bytes:
                raise UpdateDownloadError(
                    f"{name} is {declared} bytes, over the "
                    f"{max_bytes // (1024 * 1024)} MiB download limit."
                )
            total = (
                expected
                if type(expected) is int and expected >= 0
                else declared
            )
            done = 0
            while True:
                if cancel is not None and cancel():
                    raise UpdateCancelled(f"Downloading {name} was cancelled.")
                if time.monotonic() > deadline:
                    raise UpdateDownloadError(
                        f"Downloading {name} took too long."
                    )
                chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                done += len(chunk)
                if done > max_bytes:
                    raise UpdateDownloadError(
                        f"{name} is over the "
                        f"{max_bytes // (1024 * 1024)} MiB download limit."
                    )
                _write_all(descriptor, chunk)
                if progress is not None:
                    progress(done, total, name)
            if type(expected) is int and done != expected:
                # GitHub's own size field disagrees with what arrived:
                # truncated or padded, either way it is not the file the
                # release metadata describes.
                raise UpdateDownloadError(
                    f"{name} arrived as {done} bytes but the release "
                    f"lists it as {expected}."
                )
        os.replace(temporary, final)
        complete = True
        return final, done
    except UpdateError:
        raise
    except HTTPError as error:
        raise UpdateDownloadError(
            f"GitHub returned HTTP {error.code} while downloading {name}."
        ) from error
    except (URLError, TimeoutError, OSError, http.client.HTTPException) as error:
        raise UpdateDownloadError(
            f"Could not download {name}: {error}"
        ) from error
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
        if not complete:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def download_release_update(assets, version, tag=None, *, cancel=None,
                            progress=None):
    """Download a release's ``.deb``, ``SHA256SUMS`` and its signature.

    ``assets``/``version``/``tag`` come from :func:`check_for_update`;
    ``cancel`` is a zero-arg callable returning True to abort, and
    ``progress(done, total, name)`` is called per chunk (``total`` may be
    ``None`` when the server declared no length).

    Returns ``{"deb", "manifest", "signature", "size", "assets"}`` with
    ``Path`` objects inside ``paths.updates_dir()`` — nothing is trusted
    yet: :func:`verify_release_update` is the gate before any install.

    Raises :class:`UpdateCancelled` or :class:`UpdateDownloadError`; a
    failed attempt removes everything it created.
    """
    tag = tag or f"v{version}"
    selected = _select_release_assets(assets, version)
    for name, asset in selected.items():
        if not _asset_url_ok(asset["url"], name, tag):
            raise UpdateDownloadError(
                f"Refusing to download {name} from an unexpected location."
            )
    directory = _prepare_updates_dir()
    deadline = time.monotonic() + _DOWNLOAD_OVERALL_SECONDS
    created = []
    try:
        manifest, _size = _fetch_asset(
            selected["SHA256SUMS"],
            directory,
            tag=tag,
            max_bytes=MAX_RELEASE_METADATA_BYTES,
            deadline=deadline,
            cancel=cancel,
            progress=progress,
        )
        created.append(manifest)
        signature = None
        if "SHA256SUMS.asc" in selected:
            signature, _size = _fetch_asset(
                selected["SHA256SUMS.asc"],
                directory,
                tag=tag,
                max_bytes=MAX_RELEASE_METADATA_BYTES,
                deadline=deadline,
                cancel=cancel,
                progress=progress,
            )
            created.append(signature)
        deb_name = f"appector_{version}_all.deb"
        deb, size = _fetch_asset(
            selected[deb_name],
            directory,
            tag=tag,
            max_bytes=MAX_DOWNLOAD_BYTES,
            deadline=deadline,
            cancel=cancel,
            progress=progress,
        )
        created.append(deb)
    except BaseException:
        # Nothing here is verified yet, so nothing here may survive a
        # failure — including a manifest that downloaded cleanly before
        # the package itself failed.
        for path in created:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return {
        "deb": deb,
        "manifest": manifest,
        "signature": signature,
        "size": size,
        "assets": selected,
    }


def discard_download(download):
    """Remove a downloaded update's files. Never raises."""
    if not isinstance(download, dict):
        return
    for key in ("deb", "manifest", "signature"):
        value = download.get(key)
        if not value:
            continue
        path = Path(value)
        try:
            if path.is_symlink() or not path.is_file():
                continue
            path.unlink()
        except OSError:
            continue


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _check_attestation(name, actual, declared, notes):
    """Compare a computed digest with GitHub's own ``digest`` field.

    Independent of the checksum manifest: one file the release process
    wrote, one the hosting platform recorded at upload time. Either one
    alone can be produced by a compromised release pipeline; both
    agreeing is what this step is for (roadmap step 3).
    """
    if declared is None:
        notes.append(f"GitHub recorded no digest for {name}.")
        return
    if not isinstance(declared, str) or not declared.startswith("sha256:"):
        raise UpdateVerificationError(
            f"GitHub's recorded digest for {name} is not a SHA-256 digest."
        )
    want = declared[len("sha256:"):].strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", want):
        raise UpdateVerificationError(
            f"GitHub's recorded digest for {name} is malformed."
        )
    if not hmac.compare_digest(actual, want):
        raise UpdateVerificationError(
            f"{name} does not match the digest GitHub recorded for it."
        )
    notes.append(f"{name} matches GitHub's recorded SHA-256 digest.")


def _read_manifest(path):
    """Parse ``sha256sum`` output into ``{name: lowercase hex digest}``."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise UpdateVerificationError(
            f"Could not read SHA256SUMS: {error}"
        ) from error
    if len(raw) > MAX_RELEASE_METADATA_BYTES:
        raise UpdateVerificationError("SHA256SUMS is larger than expected.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UpdateVerificationError(
            "SHA256SUMS is not a UTF-8 text file."
        ) from error
    entries = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9A-Fa-f]{64}) [ *](\S.*)", line)
        if match is None:
            continue
        entries[match.group(2)] = match.group(1).lower()
    if not entries:
        raise UpdateVerificationError("SHA256SUMS contains no checksums.")
    return entries


def _deb_control_fields(path):
    """``dpkg-deb --field`` output as a parsed control record."""
    if shutil.which("dpkg-deb") is None:
        raise UpdateVerificationError(
            "dpkg-deb is not installed, so the downloaded package cannot "
            "be inspected — nothing will be installed unverified."
        )
    try:
        result = subprocess.run(
            ["dpkg-deb", "--field", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UpdateVerificationError(
            f"Could not read the package metadata: {error}"
        ) from error
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or (
            f"dpkg-deb exited with status {result.returncode}"
        )
        raise UpdateVerificationError(
            "The downloaded file is not a readable Debian package: "
            f"{detail}"
        )
    return Parser().parsestr(result.stdout)


def _versions_equal(first, second):
    try:
        first = _debian_version(first)
        second = _debian_version(second)
    except ValueError:
        return False
    if first == second:
        return True
    try:
        result = subprocess.run(
            ["dpkg", "--compare-versions", first, "eq", second],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def installed_deb_version():
    """The installed ``appector`` package's version, or ``None``.

    ``None`` means "not installed as a .deb" (a source checkout, an
    AppImage) — not "unknown", so the caller can skip the
    newer-than-installed comparison instead of guessing.
    """
    try:
        result = subprocess.run(
            ["dpkg-query", "-W", "-f=${Version}", "appector"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    version = (result.stdout or "").strip()
    return version if result.returncode == 0 and version else None


def verify_release_update(download, version, *, installed_version=None,
                          keyring=ARCHIVE_KEYRING):
    """Verify a downloaded release package end to end (roadmap step 3).

    In order: GitHub's digest of the manifest, the detached signature
    over it (5.1a — a *failed* signature aborts, a missing gpgv or
    keyring only downgrades to a note because the two attestations below
    still apply), the manifest's entry for the package, GitHub's digest
    of the package, and finally the package's own control data: name
    ``appector``, architecture ``all``, the release's version, and newer
    than what is installed.

    Any mismatch discards the download and raises
    :class:`UpdateVerificationError` — a failed check never leaves a
    verified-looking file behind for a later, weaker path to pick up.
    """
    try:
        return _verify_release_update(
            download,
            version,
            installed_version=installed_version,
            keyring=keyring,
        )
    except UpdateVerificationError:
        discard_download(download)
        raise
    except OSError as error:
        discard_download(download)
        raise UpdateVerificationError(
            f"Could not read the downloaded update: {error}"
        ) from error


def _verify_release_update(download, version, *, installed_version, keyring):
    if not isinstance(download, dict):
        raise UpdateVerificationError("There is no downloaded update to verify.")
    deb_path = Path(download["deb"])
    manifest_path = Path(download["manifest"])
    signature_path = download.get("signature")
    assets = download.get("assets") or {}
    notes = []

    manifest_digest = _sha256_file(manifest_path)
    _check_attestation(
        "SHA256SUMS",
        manifest_digest,
        (assets.get("SHA256SUMS") or {}).get("digest"),
        notes,
    )

    if signature_path is None:
        notes.append(
            "This release has no signed checksum manifest (it predates "
            "signed releases); verify SHA256SUMS.asc on the release page "
            "if you want the extra assurance: "
            f"https://github.com/{RELEASE_REPOSITORY}/releases"
        )
        signature_status = VERIFY_UNAVAILABLE
    else:
        signature_status, message = verify_checksum_signature(
            manifest_path, signature_path, keyring=keyring
        )
        if signature_status == VERIFY_FAILED:
            raise UpdateVerificationError(message)
        notes.append(message)

    entries = _read_manifest(manifest_path)
    deb_name = deb_path.name
    expected = entries.get(deb_name)
    if expected is None:
        raise UpdateVerificationError(
            f"SHA256SUMS does not list {deb_name}, so the download "
            "cannot be verified."
        )
    actual = _sha256_file(deb_path)
    if not hmac.compare_digest(actual, expected):
        raise UpdateVerificationError(
            f"{deb_name} does not match the checksum in SHA256SUMS."
        )
    notes.append(f"{deb_name} matches SHA256SUMS.")
    _check_attestation(
        deb_name,
        actual,
        (assets.get(deb_name) or {}).get("digest"),
        notes,
    )

    fields = _deb_control_fields(deb_path)
    package = str(fields.get("Package", "")).strip()
    architecture = str(fields.get("Architecture", "")).strip()
    deb_version = str(fields.get("Version", "")).strip()
    if package != "appector":
        raise UpdateVerificationError(
            f"The downloaded package is {package!r}, not 'appector'."
        )
    if architecture != "all":
        raise UpdateVerificationError(
            f"The downloaded package is built for {architecture!r}, "
            "not 'all'."
        )
    if not deb_version or not _versions_equal(deb_version, version):
        raise UpdateVerificationError(
            f"The downloaded package is version {deb_version or '?'} but "
            f"the release is {version}."
        )
    installed = (
        installed_version
        if installed_version is not None
        else installed_deb_version()
    )
    if installed is not None:
        try:
            newer = _is_newer(deb_version, installed)
        except (ValueError, RuntimeError) as error:
            raise UpdateVerificationError(
                f"Could not compare the downloaded version with the "
                f"installed one: {error}"
            ) from error
        if not newer:
            raise UpdateVerificationError(
                f"The downloaded version {deb_version} is not newer than "
                f"the installed {installed}."
            )

    return {
        "sha256": actual,
        "version": deb_version,
        "size": download.get("size"),
        "signature": signature_status,
        "notes": notes,
    }
