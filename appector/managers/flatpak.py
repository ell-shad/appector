"""Flatpak operations, extracted from actions.py (ADR-0002).

One cohesive surface for the Flatpak package manager: remotes, app-ID and
.flatpakref installs (https-only, review-bound — S3), batch installs,
and the unused-runtime cleanup. `actions` re-exports these names for
callers; new Flatpak code belongs here.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

# _maybe_delete_source_file and get_removal_size_estimate live in
# actions.py; importing them here would create a cycle (actions imports
# this module for the re-exports), so they are resolved lazily at the
# call sites that need them.
from .. import helper_client
from .._proc import _log_action, _run_command_stream
from ..paths import state_dir  # noqa: F401  (kept for callers patching paths)
# ASYNC-1: install/cleanup results are dialog-facing, so failures are
# mapped sentences (result.py is import-cycle free).
from ..result import describe_exit

FLATPAK_PROMPT_RE = re.compile(
    r"(\[(?:y/n|Y/n|n/Y|n/y)\])|(proceed with these changes)",
    re.IGNORECASE,
)

# An ``uninstall --unused`` preview lists what it would remove as ref
# strings (app/runtime/branch). Shared by the preview itself and the
# storage-health page (§14 N-6) so the two can never drift apart.
UNUSED_REF_RE = re.compile(
    r"\b((?:[A-Za-z0-9_-]+\.)+[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+)\b"
)


def find_unused_refs(text):
    """The ref strings an unused-runtime preview mentions, in order."""
    return list(dict.fromkeys(UNUSED_REF_RE.findall(text or "")))

FLATHUB_REMOTE_NAME = "flathub"
FLATHUB_REMOTE_URL = "https://dl.flathub.org/repo/"

# G-01: the install dialog asks whether Flathub exists on every keystroke,
# and each answer used to spawn `flatpak remotes`. A short cache keeps typing
# off the subprocess path; adding the remote invalidates it.
_FLATHUB_REMOTE_CACHE_TTL = 30.0
_flathub_remote_cache: dict[bool, tuple[float, bool]] = {}


def invalidate_flathub_remote_cache() -> None:
    _flathub_remote_cache.clear()


def _maybe_delete_source_file(path, delete_source, message):
    """Lazy re-export to avoid a circular import with actions."""
    from .shared import _maybe_delete_source_file as _impl

    return _impl(path, delete_source, message)


def _run_command(cmd, **kwargs):
    """Lazy re-export to avoid a circular import with _proc."""
    from .._proc import _run_command as _impl

    return _impl(cmd, **kwargs)


def get_removal_size_estimate(*args, **kwargs):
    """Lazy re-export to avoid a circular import with actions."""
    from ..actions import get_removal_size_estimate as _impl

    return _impl(*args, **kwargs)



def get_flatpak_remotes(user_install: bool = True):
    """
    Returns a list of configured Flatpak remote names.
    """

    flatpak_command = shutil.which("flatpak")

    if not flatpak_command:
        return []

    scope = "--user" if user_install else "--system"

    cmd = [
        flatpak_command,
        "remotes",
        scope,
        "--columns=name",
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=10,
            env={**os.environ, "LC_ALL": "C"},
        )

        if result.returncode != 0:
            return []

        return [
            line.strip()
            for line in result.stdout.splitlines()
            if line.strip()
        ]
    except (OSError, subprocess.SubprocessError):
        return []


def flathub_remote_exists(user_install: bool = True) -> bool:
    """
    Checks whether the Flathub remote exists in the selected scope.

    The answer is cached briefly (G-01): the caller is a per-keystroke dialog
    update, so it must not run a subprocess every time.
    """

    key = bool(user_install)
    now = time.monotonic()
    cached = _flathub_remote_cache.get(key)
    if cached is not None and now - cached[0] < _FLATHUB_REMOTE_CACHE_TTL:
        return cached[1]

    try:
        exists = FLATHUB_REMOTE_NAME in get_flatpak_remotes(key)
    except (OSError, ValueError) as error:
        # Unknown state is reported as "not added" so the dialog offers the
        # add button; the log keeps the reason for the failure.
        logging.getLogger(__name__).warning(
            "Could not read the Flatpak remotes: %s", error
        )
        exists = False
    _flathub_remote_cache[key] = (now, exists)
    return exists


def add_flathub_remote(user_install: bool = True):
    """
    Adds the Flathub remote.

    For user installation:
        flatpak remote-add --user --if-not-exists flathub <url>

    For system installation:
        pkexec flatpak remote-add --system --if-not-exists flathub <url>
    """

    flatpak_command = shutil.which("flatpak")

    if not flatpak_command:
        return False, "flatpak command not found."

    scope = "--user" if user_install else "--system"

    base_cmd = [
        flatpak_command,
        "remote-add",
        scope,
        "--if-not-exists",
        FLATHUB_REMOTE_NAME,
        FLATHUB_REMOTE_URL,
    ]

    if user_install:
        cmd = base_cmd
    else:
        # S6: no silent unprivileged fallback — adding a system-wide remote
        # needs root, and pretending otherwise fails late and confusingly.
        pkexec_command = shutil.which("pkexec")
        if not pkexec_command:
            return False, (
                "pkexec is required to add a system-wide Flatpak remote, but "
                "it is not installed."
            )
        cmd = [pkexec_command, *base_cmd]

    _log_action(f"FLATHUB_ADD_START cmd={shlex.join(cmd)}")

    success, message = _run_command(cmd)

    if success:
        _log_action(f"FLATHUB_ADD_SUCCESS scope={scope}")
        invalidate_flathub_remote_cache()
    else:
        _log_action(f"FLATHUB_ADD_FAILED scope={scope} error={message}")

    return success, message


def _flatpak_install_command(
    target: str,
    user_install: bool = True,
    remote: str | None = None,
):
    """
    Builds a Flatpak install command for a target.

    Target can be:
    - app ID (requires an explicit remote so a different configured remote
      cannot satisfy the ID, S3)
    - local .flatpakref path (absolute)
    - remote .flatpakref URL (https:// only)
    """

    flatpak_command = shutil.which("flatpak")

    if not flatpak_command:
        return None, "flatpak command not found."

    scope = "--user" if user_install else "--system"

    cmd = [
        flatpak_command,
        "install",
        "-y",
        scope,
    ]

    if remote:
        cmd.append(remote)

    # Option terminator: nothing after this can be parsed as a flag, even
    # if a file name or app id were to start with "-". Local file targets
    # are passed as absolute paths by their callers (S3); URLs and app IDs
    # are used verbatim.
    cmd.append("--")
    cmd.append(str(target))

    if not user_install:
        pkexec_command = shutil.which("pkexec")
        if not pkexec_command:
            return None, (
                "pkexec is required to install system-wide Flatpak apps, but "
                "it is not installed."
            )
        cmd = [pkexec_command, *cmd]

    return cmd, None


def _flatpak_is_installed(app_id: str, user_install: bool, runtime: bool = False) -> bool:
    """Locale-independent installed pre-check via `flatpak info` (F11, F-08).

    This is the only authority for "already installed": success is the
    command's exit code, never the wording of install output.
    """
    flatpak_command = shutil.which("flatpak")
    if not flatpak_command:
        return False
    scope = "--user" if user_install else "--system"
    kind = "--runtime" if runtime else "--app"
    try:
        result = subprocess.run(
            [flatpak_command, "info", kind, scope, app_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def install_flatpak_app_id(app_id: str, user_install: bool = True, output_callback=None):
    """
    Installs a Flatpak app by app ID.

    The remote is passed explicitly (`flatpak install flathub <id>`) so the
    ID cannot be resolved through a different configured remote (S3).
    """

    app_id = app_id.strip()

    if not app_id:
        return False, "Flatpak app ID is empty."

    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", app_id):
        return False, "Invalid Flatpak app ID.\n\nExample: org.example.GraphicsEditor"

    if not flathub_remote_exists(user_install):
        return False, (
            "The Flathub remote is not configured in this scope.\n"
            "Add Flathub first, then install the app."
        )

    if _flatpak_is_installed(app_id, user_install):
        _log_action(f"FLATPAK_INSTALL_ALREADY_INSTALLED app_id={app_id}")
        return True, f"Already installed: {app_id}"

    cmd, error = _flatpak_install_command(
        app_id, user_install, remote=FLATHUB_REMOTE_NAME
    )

    if error:
        return False, error

    _log_action(f"FLATPAK_INSTALL_START cmd={shlex.join(cmd)}")

    # F-08: the exit code decides. A non-zero run stays a failure even when
    # its output mentions "already installed"; the pre-check above is what
    # recognizes an existing install. That keeps the result independent of
    # flatpak's (localized) wording.
    success, message = _run_command_stream(cmd, output_callback)

    if success:
        _log_action(f"FLATPAK_INSTALL_SUCCESS app_id={app_id}")
        return True, message

    hint = ""
    if (
        "No refs found" in message
        or "No remote refs" in message
        or "Unable to find" in message
    ):
        hint = (
            "\n\nHint: The app was not found in your configured Flatpak remotes.\n"
            "If you are installing from Flathub, add the Flathub remote first."
        )

    _log_action(f"FLATPAK_INSTALL_FAILED app_id={app_id} error={message}")

    # ASYNC-1: the remote hint was matched against the raw output above and
    # the raw output is logged; the dialog gets the mapped sentence + hint.
    return False, describe_exit(None, message, "Flatpak install") + hint


def parse_flatpak_app_inputs(text: str):
    """Validate and deduplicate newline-separated Flatpak IDs or Flathub URLs."""
    app_ids = []
    issues = []
    seen = set()

    for line_number, raw_value in enumerate(text.splitlines(), start=1):
        value = raw_value.strip()

        if not value:
            continue

        app_id = extract_flathub_app_id(value) or value

        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", app_id):
            issues.append(f"Line {line_number}: invalid app ID or Flathub URL.")
            continue

        if app_id in seen:
            issues.append(f"Line {line_number}: duplicate app ignored ({app_id}).")
            continue

        seen.add(app_id)
        app_ids.append(app_id)

    return app_ids, issues


def install_flatpak_app_id_batch(app_ids, user_install: bool = True, output_callback=None):
    """Install a sequence of validated Flatpak app IDs, continuing after failures."""
    if not app_ids:
        return True, "Installed (0): none\nAlready installed (0): none\nFailed (0): none", 0

    installed = []
    already_installed = []
    failures = []
    success_count = 0
    total = len(app_ids)

    for index, app_id in enumerate(app_ids, start=1):
        if output_callback:
            output_callback(f"[{index}/{total}] Installing {app_id}…")

        was_installed = _flatpak_is_installed(app_id, user_install)
        success, message = install_flatpak_app_id(
            app_id,
            user_install,
            output_callback,
        )

        if success:
            success_count += 1
            if was_installed:
                already_installed.append(app_id)
                result = "ALREADY INSTALLED"
            else:
                installed.append(app_id)
                result = "INSTALLED"
        else:
            message_lines = (message or "").splitlines()
            first_line = message_lines[0] if message_lines else "Installation failed"
            failures.append(f"{app_id}: {first_line}")
            result = "FAILED"

        if output_callback:
            output_callback(f"[{index}/{total}] {result} {app_id}")

    summary = _format_flatpak_batch_summary(
        installed,
        already_installed,
        failures,
    )

    return not failures, summary, success_count


def _format_flatpak_batch_summary(installed, already_installed, failures):
    def format_section(title, entries):
        if not entries:
            return f"{title} (0): none"
        return f"{title} ({len(entries)}):\n" + "\n".join(
            f"  {entry}" for entry in entries[:20]
        )

    sections = [
        format_section("Installed", installed),
        format_section("Already installed", already_installed),
        format_section("Failed", failures),
    ]

    if len(installed) > 20 or len(already_installed) > 20 or len(failures) > 20:
        sections.append("Lists are limited to the first 20 entries per section.")

    return "\n\n".join(sections)


def install_flatpak_bundle(
    path: str,
    user_install: bool = True,
    output_callback=None,
    delete_source: bool = False,
):
    """
    Install a local .flatpak bundle — an offline Flatpak installer (§14 N-7).

    A bundle carries its own refs, metadata and signature and installs
    without contacting any remote, so there is nothing to review beyond
    the file itself and the command is the plain ``flatpak install -y``
    through the shared builder: the ``--`` terminator, the pkexec wrap
    for system scope and the S3 guarantees all come along for free.

    Exit code decides (F-08): a bundle that is already installed ends
    as "Nothing to do" with exit 0 and counts as success — flatpak's
    own wording travels to the report.
    """
    source = Path(path).expanduser()
    if source.suffix.lower() != ".flatpak":
        return False, f"Not a Flatpak bundle: {source}"
    if not source.is_file():
        return False, f"Flatpak bundle not found: {source}"

    cmd, error = _flatpak_install_command(str(source.resolve()), user_install)
    if error:
        return False, error

    _log_action(f"FLATPAK_BUNDLE_INSTALL_START cmd={shlex.join(cmd)}")
    success, message = _run_command_stream(cmd, output_callback)

    if success:
        _log_action(f"FLATPAK_BUNDLE_INSTALL_SUCCESS file={source.name}")
        message = _maybe_delete_source_file(source, delete_source, message)
        return True, message

    _log_action(
        f"FLATPAK_BUNDLE_INSTALL_FAILED file={source.name} error={message}"
    )
    return False, describe_exit(None, message, "Flatpak bundle install")


def install_flatpak_bundle_batch(
    paths,
    user_install: bool = True,
    output_callback=None,
    delete_source: bool = False,
):
    """Install local .flatpak bundles one at a time, continuing after failures.

    Returns ``(success, summary, count)`` in the shape the install
    controller's finish handler already expects.
    """
    if not paths:
        return True, "Installed (0): none\nAlready installed (0): none\nFailed (0): none", 0

    installed = []
    failures = []
    total = len(paths)

    for index, path in enumerate(paths, start=1):
        name = Path(path).name
        if output_callback:
            output_callback(f"[{index}/{total}] Installing {name}…")

        success, message = install_flatpak_bundle(
            path,
            user_install,
            output_callback,
            delete_source,
        )

        if success:
            installed.append(name)
            result = "INSTALLED"
        else:
            message_lines = (message or "").splitlines()
            first_line = message_lines[0] if message_lines else "Installation failed"
            failures.append(f"{name}: {first_line}")
            result = "FAILED"

        if output_callback:
            output_callback(f"[{index}/{total}] {result} {name}")

    summary = _format_flatpak_batch_summary(installed, [], failures)
    return not failures, summary, len(installed)


def extract_flathub_app_id(value: str):
    """Return the app ID from a Flathub app page URL, if value is one."""
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None

    if (
        parsed.scheme.lower() not in {"http", "https"}
        or hostname is None
        or hostname.lower() not in {"flathub.org", "www.flathub.org"}
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
    ):
        return None

    segments = [segment for segment in parsed.path.split("/") if segment]

    if (
        len(segments) == 3
        and re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", segments[0])
        and segments[1] == "apps"
    ):
        app_id = segments[2]
    elif len(segments) == 2 and segments[0] == "apps":
        app_id = segments[1]
    else:
        return None

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", app_id):
        return None

    return app_id


FLATPAKREF_REVIEW_FIELDS = (
    ("Name", "App name"),
    ("Branch", "Branch"),
    ("Url", "Repository URL"),
    ("SuggestRemoteName", "Suggested remote name"),
    ("RuntimeRepo", "Runtime repository"),
    ("GPGKey", "GPG key"),
    ("IsRuntime", "Is a runtime"),
)


def parse_flatpakref_file(path):
    """Parse a local .flatpakref file into its key/value pairs (S3).

    The file is simple `Key=Value` text without groups. Returns a dict with
    lowercased keys.
    """
    fields = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                fields.setdefault(key.strip().lower(), value.strip())
    except OSError:
        pass
    return fields


def _flatpakref_ref_identity(fields):
    """The app ID and app/runtime kind a ref file declares (F-08)."""
    app_id = str(fields.get("name", "") or "").strip()
    runtime = str(fields.get("isruntime", "") or "").strip().lower() in {
        "true",
        "yes",
        "1",
    }
    return app_id, runtime


def flatpakref_installed(path, user_install: bool, reviewed_fields=None) -> bool:
    """Whether a .flatpakref's app or runtime is already installed (F-08).

    Batches use this instead of parsing install output, so the summary's
    "already installed" list follows the same exit-code check that the
    install path uses.
    """
    fields = reviewed_fields or parse_flatpakref_file(path)
    app_id, runtime = _flatpakref_ref_identity(fields)
    if not app_id:
        return False
    return _flatpak_is_installed(app_id, user_install, runtime)


def flatpakref_https_ok(fields) -> bool:
    """S3: repositories declared by a ref file must use https://."""
    for key in ("url", "runtimerepo"):
        value = str(fields.get(key, "") or "").strip()
        if value and value.lower().startswith("http://"):
            return False
    return True


def _flatpakref_endpoint_problem(fields):
    """FLATPAK-1: allowlist the endpoints a ref file may declare.

    Only ``https`` URLs are accepted; anything else (file, ftp, ssh, a
    scheme-less string), embedded credentials, or a URL without a host is
    refused before the file reaches flatpak. ``GPGKey`` is checked too when
    it is a URL.
    """
    for key in ("url", "runtimerepo", "gpgkey"):
        value = str(fields.get(key, "") or "").strip()
        if not value:
            continue
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        if scheme != "https":
            label = scheme or "no scheme"
            return (
                f"The {key.capitalize()} endpoint uses {label}; only HTTPS "
                "endpoints are accepted."
            )
        if parts.username or parts.password:
            return (
                f"The {key.capitalize()} endpoint embeds credentials, which "
                "a reviewed reference file must not carry."
            )
        if not parts.hostname:
            return f"The {key.capitalize()} endpoint has no host name."
    return None


def _copy_with_digest(source, destination):
    """Copy one file and return the SHA-256 of the bytes actually copied."""
    digest = hashlib.sha256()
    with open(source, "rb") as source_file, open(destination, "xb") as output:
        while True:
            chunk = source_file.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            output.write(chunk)
    os.chmod(destination, 0o600)
    return digest.hexdigest()


class FlatpakRefReview:
    """FLATPAK-1: reviewed .flatpakref bytes, staged before confirmation.

    Each file is copied once, while hashing, into a private 0700 directory
    that lives until the install finishes. The install consumes the staged
    copy (system scope sends its digest to the helper), so replacing the
    original after review cannot change the installed payload.
    """

    def __init__(self, paths):
        self._temporary = tempfile.TemporaryDirectory(
            prefix="appector-flatpakref-"
        )
        os.chmod(self._temporary.name, 0o700)
        self.entries = {}
        self.fields_by_path = {}
        self.texts = []
        try:
            self._stage_all(paths)
        except Exception:
            self.close()
            raise

    def _stage_all(self, paths):
        for raw_path in paths:
            original = Path(raw_path).expanduser().absolute()
            fields = parse_flatpakref_file(original)
            if not fields:
                raise ValueError(
                    f"Could not read the Flatpak reference file: {original}"
                )
            problem = _flatpakref_endpoint_problem(fields)
            if problem:
                raise ValueError(f"{original.name}: {problem}")
            staged = Path(self._temporary.name) / (
                f"{len(self.entries):04d}-{original.name}"
            )
            digest = _copy_with_digest(original, staged)
            staged_fields = parse_flatpakref_file(staged)
            if staged_fields != fields:
                raise ValueError(
                    "The .flatpakref file changed while it was being "
                    f"reviewed: {original.name}. Review it again."
                )
            key = str(original)
            self.entries[key] = {
                "staged": str(staged),
                "sha256": digest,
                "fields": staged_fields,
            }
            self.fields_by_path[key] = staged_fields
            self.texts.append(flatpakref_review_text(staged))

    def close(self):
        self._temporary.cleanup()


def flatpakref_review_text(path) -> str:
    """Human-readable review of one local .flatpakref file (S3).

    The user must see what a ref file will add (remote, GPG key, runtime
    repository) before it is handed to flatpak.
    """
    fields = parse_flatpakref_file(path)
    if not fields:
        return f"Could not read the Flatpak reference file: {path}"

    lines = [f"Flatpak reference file: {Path(path).name}", ""]
    for key, label in FLATPAKREF_REVIEW_FIELDS:
        value = fields.get(key.lower(), "")
        if value:
            lines.append(f"{label}: {value}")

    has_gpg_key = bool(fields.get("gpgkey"))
    lines.append(
        "Embedded GPG key: yes (the remote will be trusted automatically)"
        if has_gpg_key
        else "Embedded GPG key: no"
    )

    endpoint_problem = _flatpakref_endpoint_problem(fields)
    if endpoint_problem:
        lines.append(f"WARNING: {endpoint_problem} Appector refuses to install it.")
    elif fields.get("url", "").lower().startswith("http://"):
        lines.append(
            "WARNING: the repository URL uses plain HTTP and could be "
            "altered in transit. Appector refuses to install it."
        )

    lines.append("")
    lines.append(
        "Installing a .flatpakref file adds its remote, its GPG key, and "
        "any runtime repository it declares to your Flatpak configuration."
    )
    return "\n".join(lines)


def _install_flatpak_location(location: str, user_install: bool = True, output_callback=None):
    """
    Installs from a location.

    Location can be:
    - local .flatpakref path (absolute)
    - remote .flatpakref URL (https:// only; http:// is refused by the
      callers that accept URLs)
    """
    if not str(location).startswith(("http://", "https://")):
        location = str(Path(location).expanduser().absolute())

    cmd, error = _flatpak_install_command(location, user_install)

    if error:
        return False, error

    _log_action(f"FLATPAK_INSTALL_LOCATION_START cmd={shlex.join(cmd)}")

    success, message = _run_command_stream(cmd, output_callback)

    if success:
        _log_action(f"FLATPAK_INSTALL_LOCATION_SUCCESS location={location}")
        return True, message

    _log_action(f"FLATPAK_INSTALL_LOCATION_FAILED location={location} error={message}")

    # ASYNC-1: the dialog gets the mapped sentence, not the raw stream.
    return False, describe_exit(None, message, "Flatpak install")


def install_flatpak_ref_file(
    path: str,
    user_install: bool = True,
    output_callback=None,
    delete_source: bool = False,
    reviewed_fields=None,
    staged=None,
):
    """
    Install a local .flatpakref file (S3, FLATPAK-1).

    ``staged`` is the entry captured by :class:`FlatpakRefReview`: the copy
    made before the user confirmed, plus its SHA-256. Installing consumes
    that copy, so the file at ``path`` can be replaced afterwards without
    changing what is installed. Without ``staged`` the file is copied and
    hashed here, immediately before install, which still removes the window
    between validation and flatpak reading the file.
    """

    ref_path = Path(path).expanduser().absolute()

    if staged:
        staged_path = Path(staged["staged"])
        fields = staged.get("fields") or parse_flatpakref_file(staged_path)
        digest = staged.get("sha256", "")
    else:
        if not ref_path.is_file():
            return False, "Selected .flatpakref file not found."
        fields = parse_flatpakref_file(ref_path)
        staged_path = None
        digest = ""

    if not fields:
        return False, f"Could not read the Flatpak reference file: {ref_path}"

    problem = _flatpakref_endpoint_problem(fields)
    if problem:
        _log_action(f"FLATPAK_REF_INSTALL_BLOCKED reason=endpoint path={ref_path}")
        return False, (
            "The .flatpakref file declares an endpoint Appector does not "
            f"accept. {problem} Review the file again."
        )

    if not flatpakref_https_ok(fields):
        _log_action(f"FLATPAK_REF_INSTALL_BLOCKED reason=plain-http path={ref_path}")
        return False, (
            "The .flatpakref file declares a repository over plain HTTP. "
            "Its contents (including the GPG key) could be altered in "
            "transit, so Appector only installs references over HTTPS."
        )

    if reviewed_fields is not None and fields != reviewed_fields:
        _log_action(f"FLATPAK_REF_INSTALL_BLOCKED reason=file-changed path={ref_path}")
        return False, (
            "The .flatpakref file changed after you reviewed it. No "
            "installation was run; review the file again."
        )

    def finish(success, message):
        if success and digest:
            message = _maybe_delete_source_file(ref_path, delete_source, message)
        return success, message

    # F-08: a ref file names its ref, so the installed state is checked with
    # `flatpak info` before anything runs. Exit codes then decide the rest;
    # install output is never parsed for "already installed".
    ref_app_id, ref_is_runtime = _flatpakref_ref_identity(fields)
    if ref_app_id and _flatpak_is_installed(ref_app_id, user_install, ref_is_runtime):
        _log_action(f"FLATPAK_REF_ALREADY_INSTALLED app_id={ref_app_id}")
        return finish(True, f"Already installed: {ref_app_id}")

    if staged_path is None:
        with tempfile.TemporaryDirectory(prefix="appector-flatpakref-") as tmp:
            staged_path = Path(tmp) / ref_path.name
            digest = _copy_with_digest(ref_path, staged_path)
            if parse_flatpakref_file(staged_path) != fields:
                _log_action(
                    f"FLATPAK_REF_INSTALL_BLOCKED reason=changed-during-copy "
                    f"path={ref_path}"
                )
                return False, (
                    "The .flatpakref file changed while it was being copied. "
                    "No installation was run; review the file again."
                )
            if not user_install:
                return finish(*_install_staged_system(staged_path, digest, output_callback))
            success, message = _install_flatpak_location(
                str(staged_path), True, output_callback
            )
            return finish(success, message)

    if not user_install:
        success, message = _install_staged_system(
            staged_path, digest, output_callback
        )
        return finish(success, message)

    success, message = _install_flatpak_location(
        str(staged_path), True, output_callback
    )
    return finish(success, message)


def _install_staged_system(staged_path, digest, output_callback=None):
    """Install a staged .flatpakref as root through the helper (FLATPAK-1)."""
    if not digest:
        return False, "The reviewed Flatpak reference has no digest; review it again."
    try:
        result = helper_client.install_flatpak_ref(
            staged_path, digest, output_callback
        )
    except (helper_client.HelperUnavailable, helper_client.HelperProtocolError) as error:
        return False, str(error)
    return result.ok, result.message


def install_flatpak_source(
    source_type: str,
    value: str,
    user_install: bool = True,
    output_callback=None,
    delete_source: bool = False,
):
    """
    Unified Flatpak installation entry point.

    source_type:
        "id"  -> Flathub/Flatpak app ID
        "ref" -> .flatpakref file or URL
    """

    value = value.strip()

    if not value:
        return False, "No Flatpak source provided."

    flathub_app_id = extract_flathub_app_id(value)

    if source_type == "id":
        return install_flatpak_app_id(
            flathub_app_id or value,
            user_install,
            output_callback,
        )

    if source_type == "ref":
        if flathub_app_id:
            return install_flatpak_app_id(
                flathub_app_id,
                user_install,
                output_callback,
            )

        if value.startswith("http://"):
            # S3: a plain-HTTP .flatpakref can be altered in transit
            # (Url=/GPGKey= swapped), so it is refused before anything is
            # fetched or run.
            _log_action("FLATPAK_REF_INSTALL_BLOCKED reason=plain-http-url")
            return False, (
                "Plain-HTTP Flatpak references are refused: the file (and "
                "the repository and GPG key it declares) could be altered "
                "in transit. Use an https:// URL instead."
            )

        if value.startswith("https://"):
            return _install_flatpak_location(
                value,
                user_install,
                output_callback,
            )

        return install_flatpak_ref_file(
            value,
            user_install,
            output_callback,
            delete_source,
        )

    return False, "Unknown Flatpak source type."


def get_flatpak_unused_preview():
    """
    Asks Flatpak for its unused-removal plan and declines the confirmation.

    The preview is produced by answering "n" to Flatpak's confirmation prompt,
    so nothing is removed. If the prompt cannot be recognised the check fails
    instead of showing a preview that may not match the real transaction.

    Returns:
        success: bool
        preview_text: str
        raw_output: str
    """
    flatpak_command = shutil.which("flatpak")
    if not flatpak_command:
        return False, "", "flatpak command not found."

    outputs = []
    previews = []
    refs_by_scope = {}
    env = os.environ.copy()
    env["LC_ALL"] = "C"

    for scope in ("--user", "--system"):
        cmd = [
            flatpak_command,
            "uninstall",
            scope,
            "--unused",
        ]
        try:
            result = subprocess.run(
                cmd,
                input="n\n",
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return False, "", f"Flatpak unused-runtime check timed out ({scope})."
        except OSError as error:
            return False, "", f"Could not check unused Flatpak runtimes ({scope}): {error}"

        output = "\n".join(
            part.strip()
            for part in (result.stdout, result.stderr)
            if part.strip()
        )
        outputs.append(f"[{scope.removeprefix('--')}]\n{output}".rstrip())

        if result.returncode == 0 and "Nothing unused to uninstall" in output:
            continue

        # Flatpak exits non-zero when the confirmation is declined. Treat that
        # as a valid preview only when the prompt is clearly recognised and
        # nothing was written to stderr.
        declined_prompt = (
            bool(FLATPAK_PROMPT_RE.search(output))
            and not result.stderr.strip()
        )

        if result.returncode != 0 and not declined_prompt:
            error = output or (
                f"Flatpak unused-runtime check failed with exit code {result.returncode}."
            )
            return False, "", f"{scope}: {error}"

        if output:
            refs = find_unused_refs(output)
            if refs:
                refs_by_scope[scope] = refs
            preview = "\n".join(
                line
                for line in output.splitlines()
                if not FLATPAK_PROMPT_RE.search(line)
            ).strip()
            if preview:
                previews.append(
                    f"{scope.removeprefix('--').title()} installation:\n{preview}"
                )

    if refs_by_scope:
        size_estimate = get_removal_size_estimate(
            [],
            flatpak_refs_by_scope=refs_by_scope,
        )
        previews.append(size_estimate)

    return True, "\n\n".join(previews), "\n\n".join(outputs)


def execute_flatpak_unused_cleanup(output_callback=None):
    """
    Executes flatpak uninstall --unused.
    Streams output line-by-line via output_callback.

    Returns:
        success: bool
        message: str
    """
    flatpak_command = shutil.which("flatpak")

    if not flatpak_command:
        return False, "flatpak command not found."

    results = []
    failures = []
    for scope in ("--user", "--system"):
        cmd = [flatpak_command, "uninstall", scope, "--unused", "-y"]
        _log_action(f"FLATPAK_UNUSED_CLEANUP_START cmd={shlex.join(cmd)}")
        success, message = _run_command_stream(
            cmd,
            output_callback=output_callback,
            timeout=900,
        )
        scope_name = scope.removeprefix("--")
        # ASYNC-1: the per-scope line is dialog-facing; a failure is the
        # mapped sentence, not the command's output.
        if success:
            results.append(f"{scope_name}: Cleanup finished.")
        else:
            results.append(
                f"{scope_name}: "
                + describe_exit(None, message, f"Flatpak {scope_name} cleanup")
            )
        if not success:
            failures.append(scope_name)

    combined = "\n\n".join(results)
    if failures:
        _log_action(
            f"FLATPAK_UNUSED_CLEANUP_FAILED scopes={','.join(failures)}"
        )
        return False, f"Cleanup failed for: {', '.join(failures)}.\n\n{combined}"

    _log_action("FLATPAK_UNUSED_CLEANUP_SUCCESS")
    return True, combined


