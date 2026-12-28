"""The privileged helper (root side). See ADR-0003.

Installed as `/usr/lib/appector/appector-helper` (root-owned, 0755) and
invoked through pkexec. Reads one JSON request from stdin, re-validates
everything as root, performs exactly one named action, and writes JSON-lines
events to stdout. Never uses a shell; never installs a user-writable path.

This module is importable so the validation and handlers can be unit-tested
without root (tests inject subprocess fakes); the `main()` entry point is
what the installed program runs.

Execution deliberately fails loudly rather than pretending to be atomic:
the helper's own re-simulation and the real apt call cannot share the dpkg
lock, so a changed package database surfaces as apt's failure and the user
re-previews. See "The simulate-to-execute window" in ADR-0003 (S-07).
"""

import hashlib
import json
import logging
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import syslog
import tempfile
import threading
from pathlib import Path

from ._proc import APT_NONINTERACTIVE_OPTIONS, _run_command_raw
from .plans import (
    Plan,
    check_apt_install_plan,
    check_apt_removal_plan,
    check_apt_upgrade_plan,
    check_cleanup_plan,
    check_leftover_plan,
    check_snap_revision_plan,
    removal_grew,
)
# ASYNC-1: the helper's `message` is what a dialog renders, so every
# handler maps failures through the shared exit-code/stderr mapper
# instead of handing back the command's raw output.
from .result import describe_exit
from .policy import (
    APT_MAX_REMOVALS,
    APT_SOURCE_URL_RE,
    APT_SPEC_RE,
    FLATPAK_REF_RE,
    SNAP_NAME_RE,
    _is_safe_package_id,
    _parse_apt_simulation_install_set,
    _parse_apt_simulation_removed_packages,
)
from . import residual
# Phase 0/1 of the cleanup roadmap: the built-in catalogue and the
# descriptor-anchored walker are shared with the GUI, so the root side
# re-computes a preview with exactly the rules the user confirmed.
from . import cleanup, cleanup_rules
# Phase 4 of the cleanup roadmap (§14 N-9): the system-scope leftover
# scan is shared with the GUI, so the root side measures with exactly
# the roots, registries and caps the preview showed, and deletes with
# the same per-folder pass the user scope uses.
from . import app_leftovers, system_leftovers
# Disabled Snap revisions (roadmap §14 N-10): pair parsing and the
# live disabled list are shared with the GUI, so the root side accepts
# exactly the shapes the preview offered and re-lists before deleting.
from . import snap_revisions

PROTOCOL_VERSION = 1

MAX_PACKAGES = {
    "remove-apt": APT_MAX_REMOVALS,
    "purge-residual": 100,
    "remove-snap": 100,
    "remove-flatpak-system": 100,
    "snap-update": 100,
    # A restore may legitimately name a whole machine's missing set, so the
    # install actions get the plan cap (1000) rather than the removal cap.
    "apt-install": 1000,
    "snap-install": 100,
    "install-flatpak-system": 100,
    # A cleanup names exactly one rule from the built-in catalogue.
    "clean-apt": 1,
    # A system-scope leftover deletion names the confirmed folder list;
    # the listing action takes none.
    "clean-leftovers-system": 100,
    # A disabled-revision removal names the confirmed name:revision list.
    "remove-snap-revision": 100,
}

# Per-action `options` surface (P1-A). An action absent from this map must
# not send `options` at all.
ALLOWED_OPTIONS = {
    "purge-residual": frozenset({"skip_unreadable_backup"}),
    # The repository URL and its keyring travel as options because the
    # handler reads them back from the normalized request.
    "enable-apt-repo": frozenset({"repo_url", "keyring_url"}),
}

ALLOWED_ACTIONS = {
    "install-deb",
    "install-flatpak-ref",
    "remove-apt",
    "purge-residual",
    "remove-snap",
    "remove-flatpak-system",
    "apt-autoremove",
    "apt-update",
    "apt-upgrade",
    "flatpak-update-system",
    "snap-update",
    # Restore installs (roadmap §6.3): symmetric to the remove/update
    # actions, plan-bound the same way, authenticated on every run.
    "apt-install",
    "snap-install",
    "install-flatpak-system",
    # Backup/restore Layer 2 (roadmap Phase 6, item 6.4e): plan-bound,
    # authenticated on every run.
    "restore-conffiles",
    # Undo last operation (roadmap Phase 6, item 6.4g).
    "undo-last-operation",
    # Enable APT repository (roadmap Phase 6, item 6.4f).
    "enable-apt-repo",
    # Package-manager cleanup (roadmap §13.4): names one built-in rule,
    # never a path or a command line.
    "clean-apt",
    # System-scope leftovers (roadmap §14 N-9): the listing measures
    # root-side because other users' homes are unreadable; the deletion
    # re-measures the confirmed set against its plan.
    "list-leftovers-system",
    "clean-leftovers-system",
    # Disabled Snap revisions (roadmap §14 N-10): snapd's own
    # `snap remove --revision`, bound to the revisions the confirmation
    # showed and re-checked root-side against the live disabled list.
    "remove-snap-revision",
}

NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# SNAP_NAME_RE / FLATPAK_REF_RE come from .policy next to the APT rule, so
# the client's backup validation and this root-side validation share one
# definition (F15).
DEB_PATH_RE = re.compile(r"^/[^\n]+\.[Dd][Ee][Bb]$")
FLATPAKREF_PATH_RE = re.compile(r"^/[^\n]+\.[Ff][Ll][Aa][Tt][Pp][Aa][Kk][Rr][Ee][Ff]$")

MAX_STRING_LENGTH = 4096
MAX_OUTPUT_EVENTS = 100000

# S-08: bound what root reads before parsing. Real requests are a few KB;
# anything larger is a mistake or an attempt to exhaust the helper.
MAX_REQUEST_BYTES = 1024 * 1024

# A purge backup manifest is a handful of KB; anything much larger is
# not something a conffile restore should read into memory.
PURGE_MANIFEST_MAX_BYTES = 4 * 1024 * 1024

HELPER_STAGING_ROOT = Path("/var/lib/appector/staging")

# Where enable-apt-repo writes (root-owned). Module-level so tests can
# point them at a temporary directory instead of the live system.
APT_SOURCES_DIR = Path("/etc/apt/sources.list.d")
APT_KEYRINGS_DIR = Path("/etc/apt/keyrings")
APT_REPO_FILE_NAME = "appector-extra.list"
KEYRING_MAX_BYTES = 1024 * 1024


class RequestError(Exception):
    """The request is malformed or violates policy; nothing was executed."""


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


def _require(condition, message):
    if not condition:
        raise RequestError(message)


def _string(value, field, max_length=MAX_STRING_LENGTH):
    _require(
        isinstance(value, str) and value and len(value) <= max_length,
        f"Field {field!r} must be a non-empty string of at most "
        f"{max_length} characters.",
    )
    _require("\n" not in value and "\r" not in value, f"Field {field!r} must not contain newlines.")
    return value


def _string_list(value, field, cap):
    _require(isinstance(value, list), f"Field {field!r} must be a list.")
    _require(len(value) <= cap, f"Field {field!r} lists more than {cap} entries.")
    result = []
    for item in value:
        result.append(_string(item, field, 512))
    _require(
        all(item and "\x00" not in item for item in result),
        f"Field {field!r} contains invalid entries.",
    )
    return result


def validate_request(request):
    """Validate an untrusted request and return a normalized copy.

    Raises RequestError on any violation. The schema is strict: unknown
    top-level keys are rejected so new fields cannot smuggle options past
    older validations.
    """
    _require(isinstance(request, dict), "Request must be a JSON object.")

    allowed_keys = {"version", "action", "nonce", "packages", "purge",
                    "plan", "plan_hash", "files", "installation", "options",
                    "backup_dir"}
    unknown = set(request) - allowed_keys
    _require(not unknown, f"Unknown request fields: {', '.join(sorted(unknown))}.")

    version = request.get("version")
    _require(version == PROTOCOL_VERSION, f"Unsupported protocol version: {version!r}")

    action = request.get("action")
    _require(action in ALLOWED_ACTIONS, f"Unknown action: {action!r}")

    nonce = request.get("nonce")
    _require(
        isinstance(nonce, str) and NONCE_RE.match(nonce),
        "A 32-hex-character nonce is required.",
    )

    normalized = {
        "version": version,
        "action": action,
        "nonce": nonce,
    }

    if action in {"remove-apt", "purge-residual", "remove-snap",
                  "remove-flatpak-system", "apt-upgrade", "flatpak-update-system",
                  "snap-update", "apt-install", "snap-install",
                  "install-flatpak-system", "clean-apt",
                  "clean-leftovers-system", "remove-snap-revision"}:
        # One-shot over-cap consent (Plan.cap_override): the two APT
        # identity lists may exceed the ordinary request ceiling when the
        # plan carries the explicit consent the confirm dialog obtained.
        # The hint only lifts the ceiling to the plan cap — the flag
        # itself is type-checked and hash-bound with the plan moments
        # later — so an unsigned request still cannot name an unbounded
        # list, and a forged consent cannot skip the plan validation.
        limit = MAX_PACKAGES.get(action, 100)
        plan_hint = request.get("plan")
        if (
            action in {"remove-apt", "purge-residual"}
            and isinstance(plan_hint, dict)
            and plan_hint.get("cap_override") is True
        ):
            limit = max(limit, 1000)
        packages = _string_list(request.get("packages"), "packages", limit)
        _require(packages, "At least one package identity is required.")
        normalized["packages"] = packages

        if action in {"remove-apt", "purge-residual", "apt-upgrade"}:
            for package_id in packages:
                _require(
                    _is_safe_package_id(package_id),
                    f"Unsafe APT package identity: {package_id!r}",
                )
        elif action == "apt-install":
            # Restore may pin a recorded version ("name=version"): the name
            # half must be a safe package id and the version half a Debian
            # version, or the plain id form applies.
            for package_id in packages:
                _require(
                    _is_safe_package_id(package_id)
                    or APT_SPEC_RE.match(package_id),
                    f"Unsafe APT package identity: {package_id!r}",
                )
        elif action in {"remove-snap", "snap-update", "snap-install"}:
            for package_id in packages:
                _require(
                    SNAP_NAME_RE.match(package_id),
                    f"Unsafe snap name: {package_id!r}",
                )
        elif action in {"remove-flatpak-system", "install-flatpak-system"}:
            for package_id in packages:
                _require(
                    FLATPAK_REF_RE.match(package_id),
                    f"Unsafe Flatpak ref: {package_id!r}",
                )
        elif action == "clean-leftovers-system":
            # Roadmap §14 N-9: the request carries folders, so the
            # catalogue shape is the whole allow-list — a direct child of
            # a known parent, normalised, in the safe name alphabet.
            for path in packages:
                _require(
                    system_leftovers.is_candidate_path(path),
                    f"Not a leftover folder this program may remove: "
                    f"{path!r}.",
                )
        elif action == "remove-snap-revision":
            # Roadmap §14 N-10: one superseded revision per pair, in the
            # snap name alphabet — the active revision never appears in
            # this shape on either side, and the handler re-checks the
            # live disabled list before running anything.
            for token in packages:
                _require(
                    snap_revisions.valid_pair(token),
                    f"Unsafe Snap revision pair: {token!r}.",
                )

    if action in {"remove-apt", "purge-residual", "apt-autoremove",
                  "apt-upgrade", "install-deb", "apt-install",
                  "snap-install", "install-flatpak-system",
                  # Roadmap Phase 6: the three restore/undo/repo actions are
                  # plan-bound like every other mutation (ADR-0003). They
                  # must be parsed here or the per-action plan checks below
                  # raise KeyError instead of a clean RequestError.
                  "restore-conffiles", "undo-last-operation",
                  "enable-apt-repo", "clean-apt",
                  "clean-leftovers-system", "remove-snap-revision"}:
        # The plan binds execution to the previewed transaction (S4).
        plan_payload = request.get("plan")
        _require(isinstance(plan_payload, dict), "A confirmed plan is required.")
        plan_keys = set(plan_payload)
        _require(
            plan_keys <= {"action", "package_ids", "removed_preview", "text",
                          "plan_hash", "effects", "cap_override"},
            f"Unknown plan fields: {', '.join(sorted(plan_keys))}.",
        )
        # Coercion is not validation (same rule as the purge flag below):
        # the over-cap consent must be a real JSON boolean before it may
        # relax the APT_MAX_REMOVALS gate.
        cap_override = plan_payload.get("cap_override", False)
        _require(
            type(cap_override) is bool,
            "plan.cap_override must be a boolean.",
        )
        plan = Plan(
            action=_string(plan_payload.get("action", ""), "plan.action", 64),
            package_ids=_string_list(
                plan_payload.get("package_ids", []), "plan.package_ids", 1000
            ),
            removed_preview=_string_list(
                plan_payload.get("removed_preview", []), "plan.removed_preview", 5000
            ),
            text="",
            effects=_string_list(
                plan_payload.get("effects", []), "plan.effects", 5000
            ),
            cap_override=cap_override,
        )
        normalized["plan"] = plan
        normalized["plan_hash"] = request.get("plan_hash")
        _require(
            isinstance(normalized["plan_hash"], str)
            and SHA256_RE.match(normalized["plan_hash"]),
            "plan_hash must be the SHA-256 of the confirmed plan.",
        )
        _require(
            plan.plan_hash == normalized["plan_hash"],
            "Plan hash mismatch: the plan does not match its hash.",
        )

    if action == "remove-apt":
        # P1-A: coercion is not validation — the non-empty string "false"
        # is truthy, so the flag must be a real JSON boolean before it may
        # choose between `apt-get remove` and the destructive
        # `apt-get purge` (which also deletes configuration files).
        purge = request.get("purge", False)
        _require(type(purge) is bool, "Field 'purge' must be a JSON boolean.")
        normalized["purge"] = purge
        # The flag and the confirmed plan must describe the same operation:
        # a purge may only execute against a purge plan, a remove only
        # against a remove plan — including the explicit batch variants.
        expected = (
            {"purge", "batch-purge"} if purge else {"remove", "batch-remove"}
        )
        _require(
            normalized["plan"].action in expected,
            "Plan action does not match the requested remove/purge "
            "operation; preview the operation again.",
        )

    if action == "apt-upgrade":
        _require(
            normalized["plan"].action == "apt-upgrade",
            "Plan action does not match an upgrade.",
        )
        _require(
            not normalized["plan"].removed_preview,
            "An upgrade plan must not preview any removals.",
        )

    if action == "apt-install":
        # Roadmap §6.3: a restore install is bound to its simulated plan
        # exactly like an upgrade is — same set, no previewed removals.
        _require(
            normalized["plan"].action == "apt-install",
            "Plan action does not match a package install.",
        )
        _require(
            not normalized["plan"].removed_preview,
            "An install plan must not preview any removals.",
        )

    if action in {"snap-install", "install-flatpak-system"}:
        _require(
            normalized["plan"].action == action,
            "Plan action does not match a package install.",
        )

    if action == "install-deb":
        # P1-C: the install executes only against the plan its review
        # confirmed — reviewed identities plus the reviewed simulation's
        # install/upgrade and removal sets.
        _require(
            normalized["plan"].action == "install-deb",
            "Plan action does not match a package install.",
        )
        _require(
            normalized["plan"].package_ids,
            "An install plan must name the reviewed packages.",
        )

    if action == "apt-autoremove":
        # The plan names the transaction *kind* — "autoremove", in the same
        # family as "remove", "purge" and "batch-remove" — while
        # "apt-autoremove" is the helper action that runs it. Both
        # plans.check_apt_removal_plan (client and root side) key on the
        # transaction kind, so demanding the helper action name here made
        # every autoremove request fail validation before it could run.
        _require(
            normalized["plan"].action == "autoremove",
            "Plan action does not match autoremove.",
        )

    if action == "remove-flatpak-system":
        installation = request.get("installation", "system")
        _require(
            isinstance(installation, str)
            and re.match(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$", installation)
            and len(installation) <= 64,
            f"Unsafe installation name: {installation!r}",
        )
        normalized["installation"] = installation

    if action == "install-flatpak-ref":
        files = request.get("files")
        _require(
            isinstance(files, list) and len(files) == 1,
            "Exactly one .flatpakref file is required.",
        )
        item = files[0]
        _require(isinstance(item, dict), "Each file entry must be an object.")
        _require(
            set(item) == {"path", "sha256"},
            "Each file entry must have exactly 'path' and 'sha256'.",
        )
        path = _string(item["path"], "files.path")
        _require(
            FLATPAKREF_PATH_RE.match(path) and os.path.isabs(path),
            f"Not an absolute .flatpakref path: {path!r}",
        )
        sha256 = _string(item["sha256"], "files.sha256")
        _require(SHA256_RE.match(sha256), "sha256 must be 64 hex characters.")
        normalized["files"] = [{"path": path, "sha256": sha256}]

    if action == "install-deb":
        files = request.get("files")
        _require(isinstance(files, list) and files, "At least one file is required.")
        _require(len(files) <= 50, "At most 50 packages per install request.")
        normalized_files = []
        for item in files:
            _require(isinstance(item, dict), "Each file entry must be an object.")
            _require(
                set(item) == {"path", "sha256"},
                "Each file entry must have exactly 'path' and 'sha256'.",
            )
            path = _string(item["path"], "files.path")
            _require(
                DEB_PATH_RE.match(path) and os.path.isabs(path),
                f"Not an absolute .deb path: {path!r}",
            )
            sha256 = _string(item["sha256"], "files.sha256")
            _require(SHA256_RE.match(sha256), "sha256 must be 64 hex characters.")
            normalized_files.append({"path": path, "sha256": sha256})
        normalized["files"] = normalized_files

    # P1-A: `options` is a strict, per-action surface. Unknown options are
    # rejected instead of silently ignored, and every value's type is
    # checked — a truthy string must never flip a behavioural switch.
    options = request.get("options")
    if options is None:
        options = {}
    _require(isinstance(options, dict), "Field 'options' must be a JSON object.")
    allowed_options = ALLOWED_OPTIONS.get(action, frozenset())
    if not allowed_options:
        _require(
            options == {},
            "Field 'options' is not accepted for this action.",
        )
    else:
        unknown_options = set(options) - set(allowed_options)
        _require(
            not unknown_options,
            f"Unknown options: {', '.join(sorted(unknown_options))}.",
        )

    if action == "purge-residual":
        skip = options.get("skip_unreadable_backup", False)
        _require(
            type(skip) is bool,
            "Option 'skip_unreadable_backup' must be a JSON boolean.",
        )
        normalized["skip_unreadable_backup"] = skip
        # The residual purge always runs `apt-get purge`; only the matching
        # purge plan may authorise it.
        _require(
            normalized["plan"].action == "purge",
            "Plan action does not match a residual purge.",
        )

    if action == "restore-conffiles":
        # Roadmap Phase 6, item 6.4e: restore conffiles from a pre-purge
        # backup. Bound to a confirmed plan exactly like apt-install —
        # same set, no previewed removals.
        packages = _string_list(request.get("packages"), "packages", 1000)
        _require(packages, "At least one package identity is required.")
        normalized["packages"] = packages
        for package_id in packages:
            _require(
                _is_safe_package_id(package_id),
                f"Unsafe package identity: {package_id!r}",
            )
        _require(
            normalized["plan"].action == "restore-conffiles",
            "Plan action does not match a conffile restore.",
        )
        _require(
            not normalized["plan"].removed_preview,
            "A restore plan must not preview any removals.",
        )
        # The plan must name exactly the packages being restored, so a
        # reviewed plan cannot be replayed against a different set.
        _require(
            sorted(normalized["plan"].package_ids) == sorted(packages),
            "Plan packages do not match the packages being restored.",
        )
        # The backup directory is optional: when absent, restore from the
        # most recent matching backup.
        backup_dir = request.get("backup_dir")
        if backup_dir is not None:
            _require(
                isinstance(backup_dir, str)
                and backup_dir.startswith("/var/backups/appector/"),
                "Backup directory must be under /var/backups/appector/.",
            )
            normalized["backup_dir"] = backup_dir

    if action == "undo-last-operation":
        # Roadmap Phase 6, item 6.4g: undo last destructive operation by
        # restoring conffiles from the last pre-purge backup. Bound to a
        # plan like any other mutation.
        packages = _string_list(request.get("packages"), "packages", 1000)
        _require(packages, "At least one package identity is required.")
        normalized["packages"] = packages
        for package_id in packages:
            _require(
                _is_safe_package_id(package_id),
                f"Unsafe package identity: {package_id!r}",
            )
        _require(
            normalized["plan"].action == "undo-last-operation",
            "Plan action does not match an undo operation.",
        )
        _require(
            not normalized["plan"].removed_preview,
            "An undo plan must not preview any removals.",
        )
        _require(
            sorted(normalized["plan"].package_ids) == sorted(packages),
            "Plan packages do not match the packages being restored.",
        )

    if action == "enable-apt-repo":
        # Roadmap Phase 6, item 6.4f: enable an APT repository. The plan
        # binds the reviewed URL to the URL that is written, so the
        # previewed repository is the one root configures.
        repo_url = options.get("repo_url")
        _require(
            isinstance(repo_url, str)
            # 512 matches the plan's per-package string cap, so a URL that
            # validates here also survives plan parsing.
            and len(repo_url) <= 512
            and APT_SOURCE_URL_RE.match(repo_url),
            f"Repo URL must be an HTTPS URL without whitespace: {repo_url!r}",
        )
        normalized["repo_url"] = repo_url

        keyring_url = options.get("keyring_url")
        if keyring_url is not None:
            _require(
                isinstance(keyring_url, str)
                and len(keyring_url) <= 512
                and APT_SOURCE_URL_RE.match(keyring_url),
                f"Keyring URL must be an HTTPS URL without whitespace: "
                f"{keyring_url!r}",
            )
            normalized["keyring_url"] = keyring_url

        _require(
            normalized["plan"].action == "enable-apt-repo",
            "Plan action does not match a repository enable.",
        )
        _require(
            not normalized["plan"].removed_preview,
            "A repository plan must not preview any removals.",
        )
        _require(
            normalized["plan"].package_ids == [repo_url],
            "Plan package does not match the requested repository.",
        )

    if action == "clean-apt":
        # Roadmap §13.4: the request names one built-in rule and the
        # confirmed plan that measured it. Paths, commands and ages all
        # come from the compiled catalogue — nothing here is attacker- or
        # GUI-supplied, so a request can only ever ask for a cleaner the
        # program already contains.
        _require(
            normalized["plan"].action == "cleanup",
            "Plan action does not match a cleanup.",
        )
        rule_id = normalized["packages"][0]
        rule = cleanup_rules.get_rule(rule_id)
        _require(rule is not None, f"Unknown cleaner: {rule_id!r}.")
        _require(
            rule.scope == cleanup_rules.SCOPE_SYSTEM,
            "Only a system cleaner runs through the helper.",
        )
        _require(rule.requires_root, "That cleaner does not need root.")
        _require(
            rule.kind in (cleanup_rules.KIND_COMMAND, cleanup_rules.KIND_WALK),
            f"Unsupported cleaner kind: {rule.kind!r}.",
        )
        _require(
            normalized["plan"].package_ids == [rule_id],
            "Plan does not match the requested cleaner.",
        )

    if action == "clean-leftovers-system":
        # Roadmap §14 N-9: the paths were shape-checked above; what has
        # to bind here is the *set* — execution may only ever touch the
        # exact folders the confirmation showed, with the amounts it
        # showed. The handler then re-measures and re-checks both.
        _require(
            normalized["plan"].action == "cleanup-leftovers",
            "Plan action does not match a leftover cleanup.",
        )
        _require(
            set(normalized["plan"].package_ids)
            == set(normalized["packages"]),
            "The confirmed plan does not match the folders being "
            "removed.",
        )
        _require(
            not normalized["plan"].effects,
            "A leftover plan must not carry install effects.",
        )

    if action == "remove-snap-revision":
        # Roadmap §14 N-10: the pairs were shape-checked above; what
        # binds here is the *set* — execution may only ever name the
        # revisions the confirmation showed. The handler then re-lists
        # the live disabled set and re-checks both.
        _require(
            normalized["plan"].action == "snap-revision",
            "Plan action does not match a Snap revision removal.",
        )
        _require(
            set(normalized["plan"].package_ids)
            == set(normalized["packages"]),
            "The confirmed plan does not match the revisions being "
            "removed.",
        )
        _require(
            not normalized["plan"].effects,
            "A Snap revision plan must not carry install effects.",
        )

    return normalized


# ---------------------------------------------------------------------------
# Root-side execution helpers
# ---------------------------------------------------------------------------


def _target_user():
    """The invoking user, for backups written into their home."""
    for variable in ("PKEXEC_UID", "SUDO_UID"):
        value = os.environ.get(variable)
        if value and value.isdigit():
            try:
                return pwd.getpwuid(int(value))
            except KeyError:
                continue
    return None


def _apt_command(apt_get, arguments, packages):
    return [
        apt_get,
        *arguments,
        *APT_NONINTERACTIVE_OPTIONS,
        "-y",
        "--",
        *packages,
    ]


def _simulate_apt(apt_get, arguments, packages):
    command = [apt_get, "--simulate", *arguments, "--", *packages]
    returncode, output = _run_command_raw(
        command,
        timeout=300,
        env_overrides={"LC_ALL": "C"},
        uses_apt=True,
    )
    removed = _parse_apt_simulation_removed_packages(output) if returncode == 0 else []
    return returncode, output, removed


class EventStream:
    """Writes JSON-lines events as they happen, with a hard cap."""

    def __init__(self, stream, nonce, cap=MAX_OUTPUT_EVENTS, cancel=None):
        self._stream = stream
        self._nonce = nonce
        self._cap = cap
        self.emitted = 0
        # CANCEL-1: the event the stdin watcher sets; handlers pass it to
        # their command runner, which then stops apt between packages.
        self.cancel = cancel if cancel is not None else threading.Event()
        self.cancelled = False

    def emit(self, event_type, **fields):
        """Write one event and return it; None once the cap is reached."""
        if self.emitted >= self._cap:
            return None
        self.emitted += 1
        payload = {
            "type": event_type,
            "nonce": self._nonce,
            "seq": self.emitted,
        }
        payload.update(fields)
        try:
            self._stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._stream.flush()
        except (OSError, ValueError):
            pass
        return payload


def _emit_package_result(stream, package, ok, message):
    """Report one package's outcome to the caller as its own event.

    A stream without ``emit`` (a defensive call path) skips silently;
    the group outcome still travels in the result event.
    """
    emit = getattr(stream, "emit", None)
    if emit is not None:
        emit("package", package=package, ok=ok, message=message)


def _run_streaming(stream, cmd, uses_apt):
    """Run one command as root, streaming output as JSON events."""
    from ._proc import run as run_command

    result = run_command(
        cmd,
        timeout=1800,
        env_overrides={"LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive",
                       "NEEDRESTART_MODE": "a", "APT_LISTCHANGES_FRONTEND": "none"},
        stream_cb=lambda line: stream.emit(
            "output", line=line[:MAX_STRING_LENGTH]
        ),
        cancel=getattr(stream, "cancel", None),
        uses_apt=uses_apt,
    )
    if result.cancelled:
        stream.cancelled = True
    return result


def _critical_apt_gate(packages, plan, actual_removed, residual=False):
    ok, message = check_apt_removal_plan(
        plan, packages, actual_removed, residual=residual
    )
    if ok:
        # check_apt_removal_plan already covers critical + cap + growth.
        return True, ""
    return False, message


# ---------------------------------------------------------------------------
# Action handlers
# ---------------------------------------------------------------------------


# S-09: directories a reviewed .deb may come from. S108 is about creating
# files here, not about naming them as accepted source roots.
_TEMP_SOURCE_ROOTS = (Path("/tmp"), Path("/var/tmp"))  # noqa: S108


def _reviewed_source_problem(path):
    """S-09: install only .deb files the invoking user owns and can own.

    Returns a problem description, or None when the source is acceptable.
    With no invoking user (direct root invocation, unit tests) there is
    nothing to compare against, so the check is skipped.
    """
    user = _target_user()
    if user is None:
        return None
    try:
        info = path.lstat()
    except OSError as error:
        return f"cannot be inspected ({error})"
    if info.st_uid != user.pw_uid:
        return "is not owned by the invoking user"
    try:
        parent = path.parent.resolve(strict=True)
    except OSError:
        return "does not exist"
    allowed = set(_TEMP_SOURCE_ROOTS)
    if user.pw_dir:
        allowed.add(Path(user.pw_dir))
    if not any(parent == root or root in parent.parents for root in allowed):
        return "is outside the invoking user's home, /tmp and /var/tmp"
    return None


def _stage_deb_sources(files, staging_dir):
    """S1: copy each source into root-owned staging while hashing.

    Root opens every source exactly once, with O_NOFOLLOW and a
    regular-file check, and hashes *the bytes it copies*. The privileged
    install then runs only on the root-owned copies, so a file swapped in
    the user-writable source directory after review cannot be installed.
    """
    staged = []
    for entry in files:
        source_path = Path(entry["path"])
        problem = _reviewed_source_problem(source_path)
        if problem:
            raise RequestError(
                f"Reviewed package {source_path} {problem}; copy it into your "
                "home or /tmp and review it again."
            )
        expected = entry["sha256"]
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            source_fd = os.open(source_path, flags)
        except OSError as error:
            raise RequestError(
                f"Could not open reviewed package {source_path}: {error}"
            ) from error
        destination_fd = None
        destination = staging_dir / f"{len(staged):04d}-{source_path.name}"
        try:
            opened_stat = os.fstat(source_fd)
            if not stat.S_ISREG(opened_stat.st_mode):
                raise RequestError(
                    f"Reviewed package is not a regular file: {source_path}"
                )
            destination_fd = os.open(
                destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            digest = hashlib.sha256()
            with os.fdopen(source_fd, "rb") as source:
                source_fd = -1
                with os.fdopen(destination_fd, "wb") as output:
                    destination_fd = None
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        output.write(chunk)
            if digest.hexdigest() != expected:
                # S1 acceptance: a swapped staged file results in refusal.
                raise RequestError(
                    f"Reviewed package changed before installation: "
                    f"{source_path.name}. The reviewed SHA-256 no longer "
                    "matches; review the package again."
                )
        except RequestError:
            _unlink_quietly(destination)
            raise
        finally:
            if source_fd >= 0:
                os.close(source_fd)
            if destination_fd is not None:
                os.close(destination_fd)
        staged.append(destination)
    return staged


def _unlink_quietly(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def handle_install_deb(request, stream):
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}
    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        return {"ok": False, "message": "dpkg-deb is not available."}

    plan = request.get("plan")
    # P1-C: the confirmed install plan is the contract this handler must
    # satisfy; validation already demands it, but the handler is the last
    # authority before anything runs as root.
    if plan is None or getattr(plan, "action", None) != "install-deb":
        return {
            "ok": False,
            "message": (
                "A confirmed install plan from a package review is "
                "required; review the packages again."
            ),
        }

    try:
        HELPER_STAGING_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(HELPER_STAGING_ROOT, 0o700)
    except OSError as error:
        return {"ok": False, "message": f"Could not create staging area: {error}"}
    with tempfile.TemporaryDirectory(prefix="install-", dir=str(HELPER_STAGING_ROOT)) as tmp:
        staging_dir = Path(tmp)
        os.chmod(staging_dir, 0o700)
        try:
            staged = _stage_deb_sources(request["files"], staging_dir)
        except RequestError as error:
            return {"ok": False, "message": str(error)}

        # P1-C: identity binding — the staged, hash-verified root copies
        # must be exactly the packages the review confirmed. The digests
        # prove the bytes; this proves the packages inside them.
        staged_names = []
        for path in staged:
            status, output = _run_command_raw(
                [dpkg_deb, "--field", str(path), "Package"],
                timeout=60,
                env_overrides={"LC_ALL": "C"},
            )
            name = (
                output.strip().splitlines()[0].strip()
                if status == 0 and output.strip()
                else ""
            )
            if status != 0 or not name:
                return {
                    "ok": False,
                    "message": (
                        f"Could not read the package name from {path.name}; "
                        "nothing was installed."
                    ),
                }
            staged_names.append(name)
        if set(staged_names) != set(plan.package_ids):
            return {
                "ok": False,
                "message": (
                    "The staged packages do not match the confirmed plan "
                    f"(plan: {', '.join(sorted(plan.package_ids))}; "
                    f"staged: {', '.join(sorted(set(staged_names)))}). "
                    "Nothing was installed; review the packages again."
                ),
            }

        # P1-C: re-simulate against the root-owned copies immediately
        # before installing, and refuse on any drift from the reviewed
        # transaction — dependency or repository state may have changed
        # since the user confirmed the preview.
        returncode, sim_output, simulated_removed = _simulate_apt(
            apt_get, ["install"], [str(path) for path in staged]
        )
        if returncode != 0:
            # ASYNC-1: a mapped sentence, not the raw simulation output.
            return {
                "ok": False,
                "message": describe_exit(
                    returncode, sim_output, "APT simulation"
                ),
            }

        extra_removed = removal_grew(plan.removed_preview, simulated_removed)
        if extra_removed:
            return {
                "ok": False,
                "message": (
                    "The APT transaction changed since it was reviewed — "
                    "the re-simulation would now also remove:\n\n"
                    + "\n".join(f"• {name}" for name in extra_removed)
                    + "\n\nNothing was installed; review the packages again."
                ),
            }

        actual_install = set(_parse_apt_simulation_install_set(sim_output))
        planned_install = set(plan.effects)
        if actual_install != planned_install:
            added = sorted(actual_install - planned_install)
            gone = sorted(planned_install - actual_install)
            details = []
            if added:
                details.append(
                    "now also installs/upgrades:\n"
                    + "\n".join(f"• {name}" for name in added)
                )
            if gone:
                details.append(
                    "no longer installs/upgrades:\n"
                    + "\n".join(f"• {name}" for name in gone)
                )
            return {
                "ok": False,
                "message": (
                    "The APT transaction changed since it was reviewed — it "
                    + " and it ".join(details)
                    + "\n\nNothing was installed; review the packages again."
                ),
            }

        command = _apt_command(
            apt_get,
            ["install"],
            [str(path) for path in staged],
        )
        result = _run_streaming(stream, command, uses_apt=True)
        if not result.success:
            # ASYNC-1: a mapped sentence, never apt's raw output.
            return {
                "ok": False,
                "message": describe_exit(
                    result.returncode, result.output, "Package install"
                ),
                "returncode": result.returncode,
            }
        return {"ok": True, "message": "Installed reviewed packages.", "staged": len(staged)}


def _metadata_gate(package_ids):
    """META-1: re-check dpkg metadata as root before changing packages.

    The user-side risk decision can be stale or skipped; root re-queries the
    only authority (dpkg) immediately before acting. A query that cannot be
    run fails closed. A package dpkg does not describe is left to the static
    policy lists, which stay the complement, not the substitute.
    """
    from .apt_metadata import MetadataUnavailable, get_apt_metadata_map

    try:
        metadata = get_apt_metadata_map(list(package_ids), strict=True)
    except MetadataUnavailable as error:
        return False, (
            "Could not verify package safety metadata, so nothing was "
            f"changed:\n{error}"
        )
    for package_id in package_ids:
        entry = metadata.get(package_id)
        if not entry:
            continue
        if (entry.get("essential") or "").lower() == "yes":
            return False, (
                f"Refusing to change {package_id}: dpkg marks it Essential."
            )
        priority = (entry.get("priority") or "").lower()
        if priority in {"required", "important"}:
            return False, (
                f"Refusing to change {package_id}: its dpkg priority is "
                f"{entry.get('priority')}."
            )
    return True, ""


def handle_install_flatpak_ref(request, stream):
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return {"ok": False, "message": "flatpak is not available."}

    try:
        HELPER_STAGING_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(HELPER_STAGING_ROOT, 0o700)
    except OSError as error:
        return {"ok": False, "message": f"Could not create staging area: {error}"}
    with tempfile.TemporaryDirectory(
        prefix="flatpakref-", dir=str(HELPER_STAGING_ROOT)
    ) as tmp:
        staging_dir = Path(tmp)
        os.chmod(staging_dir, 0o700)
        try:
            staged = _stage_deb_sources(request["files"], staging_dir)
        except RequestError as error:
            return {"ok": False, "message": str(error)}

        # FLATPAK-1: root installs only the root-owned copy, after verifying
        # the digest of the bytes it copied, so a source file swapped after
        # review cannot change the installed payload.
        command = [
            flatpak,
            "install",
            "-y",
            "--system",
            "--noninteractive",
            "--",
            str(staged[0]),
        ]
        result = _run_streaming(stream, command, uses_apt=False)
        if not result.success:
            # ASYNC-1: a mapped sentence, never flatpak's raw output.
            return {
                "ok": False,
                "message": describe_exit(
                    result.returncode, result.output, "Flatpak install"
                ),
                "returncode": result.returncode,
            }
        return {
            "ok": True,
            "message": "Installed the reviewed Flatpak reference.",
        }


def handle_remove_apt(request, stream):
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}

    packages = request["packages"]
    plan = request.get("plan")
    # P1-A: validate_request() already binds the flag to the plan; re-check
    # here because *this* function chooses between `remove` and `purge`.
    # A contradictory request must refuse before any simulation or command.
    purge = request.get("purge", False)
    if not isinstance(purge, bool):
        return {"ok": False, "message": "Field 'purge' must be a JSON boolean."}
    expected = (
        {"purge", "batch-purge"} if purge else {"remove", "batch-remove"}
    )
    if plan is not None and getattr(plan, "action", None) not in expected:
        return {
            "ok": False,
            "message": (
                "Plan action does not match the requested remove/purge "
                "operation; preview the operation again."
            ),
        }
    action = "purge" if purge else "remove"

    returncode, output, actual_removed = _simulate_apt(apt_get, [action], packages)
    if returncode != 0:
        # ASYNC-1: mapped sentence (lock wording, quoted E: line), not the
        # raw simulation output.
        return {
            "ok": False,
            "message": describe_exit(returncode, output, "APT simulation"),
        }

    ok, message = _critical_apt_gate(packages, plan, actual_removed)
    if not ok:
        return {"ok": False, "message": message}

    ok, message = _metadata_gate(actual_removed or packages)
    if not ok:
        return {"ok": False, "message": message}

    backup_note = ""
    if purge:
        # S-01: the confirmation dialog promises that configuration files
        # are backed up as root before a purge, so make that true instead of
        # running apt-get purge with no copy.
        from . import residual as residual_module

        try:
            backup_dir, backed_up_count = (
                residual_module._backup_user_conffiles(packages)
            )
        except OSError as error:
            return {
                "ok": False,
                "message": f"Backup failed; purge not run:\n{error}",
            }
        if backup_dir is not None:
            backup_note = (
                f"Pre-purge configuration backup written to {backup_dir} "
                f"({backed_up_count} file(s))."
            )
            stream.emit("backup", path=str(backup_dir), files=backed_up_count)
        try:
            residual_module.prune_old_purge_backups()
        except OSError:
            pass

    command = _apt_command(apt_get, [action], packages)
    result = _run_streaming(stream, command, uses_apt=True)
    if result.success:
        ok, message = True, "Removed."
    elif getattr(stream, "cancelled", False):
        # ASYNC-1: the dialog gets a sentence — the streamed run itself is
        # already shown line by line in the output pane. The backup note is
        # curated text this handler wrote, so it stays.
        ok, message = False, describe_exit(
            result.returncode, result.output, "APT removal"
        )
    else:
        # Isolation: one package apt refuses must not cancel the rest of
        # the confirmed batch. Each retry removes a subset of the
        # confirmed plan, so the S4 binding still holds; every outcome
        # travels back as its own event, so the caller labels each app
        # with its own result.
        ok, message = _remove_apt_isolated(
            stream, apt_get, action, packages, result
        )
    if backup_note:
        message = f"{message}\n\n{backup_note}"
    return {
        "ok": ok,
        "message": message,
        "returncode": result.returncode,
    }


def _remove_apt_isolated(stream, apt_get, action, packages, batch_result):
    """Retry a refused batch one package at a time; report each outcome.

    Returns ``(ok, message)``: ok only once every package is removed, and
    a sentence that names what is still in the way — with the first
    failure's mapped reason attached, so a caller that never saw the
    per-package events still learns why, never apt's raw output. A run
    the user cancelled emits nothing, so the caller can still call that
    package cancelled rather than failed.
    """
    failed = []
    for package in packages:
        if getattr(stream, "cancelled", False):
            break
        single = _run_streaming(
            stream, _apt_command(apt_get, [action], [package]), uses_apt=True
        )
        reason = (
            "Removed."
            if single.success
            else describe_exit(single.returncode, single.output, "APT removal")
        )
        if not getattr(single, "cancelled", False):
            _emit_package_result(stream, package, single.success, reason)
        if not single.success:
            failed.append((package, reason))
    if getattr(stream, "cancelled", False):
        return False, describe_exit(
            batch_result.returncode, batch_result.output, "APT removal"
        )
    if not failed:
        return True, "Removed."
    shown = ", ".join(package for package, _reason in failed[:10])
    if len(failed) > 10:
        shown += "…"
    first_reason = failed[0][1].splitlines()[0]
    return False, (
        f"{len(failed)} of {len(packages)} package(s) could not be "
        f"removed: {shown}.\n\n{first_reason}"
    )


def handle_purge_residual(request, stream):
    """Backup + purge of residual configurations, all as root (S2/S9)."""
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}

    packages = request["packages"]
    plan = request["plan"]

    from . import residual as residual_module

    backup_note = ""

    try:
        status_map = residual_module._dpkg_status_map()
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"ok": False, "message": f"Could not verify residual state: {error}"}

    residual_set = {
        package
        for package, status in status_map.items()
        if status[:2] == "rc"
    }
    missing = [p for p in packages if p not in residual_set]
    if missing:
        return {
            "ok": False,
            "message": (
                "No longer in residual-configuration state (they may have "
                "been reinstalled):\n" + "\n".join(missing)
            ),
        }
    conflicts = residual_module._multiarch_conflicts(packages, status_map)
    if conflicts:
        return {
            "ok": False,
            "message": (
                "Multi-arch conflict: another architecture instance of "
                "these packages is installed:\n"
                + "\n".join(
                    f"{package}: {', '.join(others)}"
                    for package, others in conflicts.items()
                )
            ),
        }

    try:
        backup_dir, backed_up_count = residual_module._backup_user_conffiles(
            packages,
            skip_unreadable=request.get("skip_unreadable_backup", False),
        )
    except OSError as error:
        return {"ok": False, "message": f"Backup failed; purge not run:\n{error}"}

    if backup_dir is not None:
        backup_note = (
            f"Pre-purge configuration backup written to {backup_dir} "
            f"({backed_up_count} file(s))."
        )
        stream.emit(
            "backup", path=str(backup_dir), files=backed_up_count
        )
    else:
        backup_note = ""

    def _abort(message):
        # S9: a backup made for a purge that never starts is discarded
        # again, so aborted attempts cannot evict older, useful backups
        # from the keep-count.
        if backup_dir is not None:
            residual_module._discard_backup(backup_dir)
        return {"ok": False, "message": message}

    # Re-verify immediately before the purge (the backup was slow).
    try:
        status_after = residual_module._dpkg_status_map()
    except (OSError, subprocess.TimeoutExpired) as error:
        return _abort(f"Re-verification failed:\n{error}")
    changed = [
        p for p in packages
        if status_after.get(p, "")[:2] != "rc"
    ]
    if changed:
        return _abort(
            "Left residual state during the backup (reinstalled?):\n"
            + "\n".join(changed)
            + "\nThe pre-purge backup was discarded again."
        )
    late_conflicts = residual_module._multiarch_conflicts(packages, status_after)
    if late_conflicts:
        return _abort(
            "Multi-arch conflict appeared during the backup.\n"
            "The pre-purge backup was discarded again."
        )

    # Plan binding for the purge set. Residual purges are exempt from the
    # critical-name rule (every identity was verified to be in rc state,
    # i.e. only leftover configuration remains); plan binding, growth and
    # the removal cap still apply.
    returncode, output, actual_removed = _simulate_apt(apt_get, ["purge"], packages)
    if returncode != 0:
        # ASYNC-1: mapped sentence, not the raw simulation output.
        return _abort(describe_exit(returncode, output, "APT purge simulation"))
    ok, message = _critical_apt_gate(
        packages, plan, actual_removed, residual=True
    )
    if not ok:
        return _abort(f"{message}\nThe pre-purge backup was discarded again.")

    command = _apt_command(apt_get, ["purge"], packages)
    result = _run_streaming(stream, command, uses_apt=True)
    # ASYNC-1: a sentence instead of apt's stdout; the backup note is this
    # handler's own curated text and stays.
    message = (
        "Residual configuration purged."
        if result.success
        else describe_exit(result.returncode, result.output, "APT purge")
    )
    if backup_note:
        message = f"{message}\n\n{backup_note}"
    return {
        "ok": result.success,
        "message": message,
        "returncode": result.returncode,
    }


def _atomic_write(path, payload, mode=0o644):
    """Write *payload* to *path* via a same-directory temp file + rename.

    A crash or a failed download must never leave a half-written file in a
    root-owned configuration directory.
    """
    path = Path(path)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    descriptor, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except OSError:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _resolve_purge_backup(backup_dir_name):
    """Resolve a purge-backup directory to a root-owned backup dir.

    Returns ``(backup_dir, error_message)``. The directory must live under
    the root-owned backup root (S-2), which also rejects ``..`` traversal
    out of ``/var/backups/appector``.
    """
    root = residual.backup_root_dir().resolve()
    candidate = Path(str(backup_dir_name))
    try:
        resolved = candidate.resolve()
    except OSError as error:
        return None, f"Backup directory is unreadable: {error}"
    if resolved == root or not resolved.is_relative_to(root):
        return None, (
            f"Backup directory must be under {root}; refusing {candidate}."
        )
    return resolved, None


def _safe_backup_file(backup_dir, rel_path):
    """Join a manifest-relative backup file onto *backup_dir*.

    Returns ``None`` for absolute paths and for anything that resolves
    outside the backup directory: an untrusted manifest must not be able
    to point root at an arbitrary file.
    """
    if not isinstance(rel_path, str) or not rel_path:
        return None
    if rel_path.startswith(("/", "\\")):
        return None
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    try:
        resolved = (backup_dir / rel_path).resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(backup_dir):
        return None
    return resolved


def _restore_conffiles_from_backup(backup_dir, packages):
    """Restore conffiles for *packages* from one pre-purge backup.

    Shared by ``restore-conffiles`` and ``undo-last-operation``: the two
    actions differ only in how the backup directory is chosen. Writes go
    only into allowlisted system paths (S-2), and only from files that are
    inside *backup_dir*.
    """
    manifest_path = backup_dir / "manifest.json"
    try:
        if manifest_path.stat().st_size > PURGE_MANIFEST_MAX_BYTES:
            return {
                "ok": False,
                "message": "Backup manifest is too large to trust; "
                           "nothing restored.",
            }
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return {
            "ok": False,
            "message": f"Backup manifest is unreadable: {error}",
        }

    if manifest.get("status") != "complete":
        return {
            "ok": False,
            "message": (
                f"Backup at {backup_dir} is incomplete "
                f"(status={manifest.get('status')!r}). Nothing restored."
            ),
        }

    backed_up_packages = set(manifest.get("packages", []))

    restored = 0
    skipped = []
    errors = []

    for package_id in packages:
        if package_id not in backed_up_packages:
            skipped.append(package_id)
            continue

        package_records = [
            record
            for record in manifest.get("files", [])
            if package_id in record.get("packages", [])
        ]
        if not package_records:
            skipped.append(package_id)
            continue

        for record in package_records:
            source_value = record.get("path", "")
            if not source_value:
                continue

            source_path = Path(source_value)

            # Only restore to allowlisted system paths (S-2).
            if not residual._is_allowlisted_system_path(source_path):
                skipped.append(f"{package_id}: {source_value} not restorable")
                continue

            backup_file = _safe_backup_file(backup_dir, record.get("backup", ""))
            if backup_file is None:
                errors.append(
                    f"{package_id}: {source_value} has an unsafe backup path"
                )
                continue
            if not backup_file.is_file():
                errors.append(
                    f"{package_id}: {source_value} backup file "
                    f"missing at {record.get('backup', '')}"
                )
                continue

            try:
                source_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(backup_file), str(source_path))
                restored += 1
            except OSError as error:
                errors.append(f"{package_id}: {source_value}: {error}")

    message_parts = []
    if restored:
        message_parts.append(f"Restored {restored} conffile(s).")
    if skipped:
        message_parts.append(f"Skipped {len(skipped)} (no backup or missing).")
    if errors:
        message_parts.append(f"Errors: {'; '.join(errors[:3])}.")

    message = " ".join(message_parts) if message_parts else "Nothing to restore."

    return {"ok": bool(restored) and not errors, "message": message}


def handle_restore_conffiles(request, stream):
    """Restore conffiles from a pre-purge backup (roadmap Phase 6, 6.4e).

    Plan-bound like every mutation: the caller must present a confirmed
    plan whose package set matches the packages being restored. Only
    packages whose backup record still exists are restored; packages whose
    backup was discarded are skipped. Runs as root via pkexec, so conffile
    paths under /etc/ can be written — only into allowlisted system
    directories (S-2), and only from inside a root-owned backup directory.
    """
    packages = request["packages"]

    backup_dir_name = request.get("backup_dir")
    if backup_dir_name:
        backup_dir, error = _resolve_purge_backup(backup_dir_name)
        if backup_dir is None:
            return {"ok": False, "message": error}
    else:
        backup_dir = residual._find_latest_backup_with_packages(packages)
        if backup_dir is None:
            return {
                "ok": False,
                "message": (
                    "No pre-purge backup found for package(s): "
                    + ", ".join(packages)
                    + "\nNothing to restore."
                ),
            }

    return _restore_conffiles_from_backup(backup_dir, packages)


def handle_undo_last_operation(request, stream):
    """Undo the last destructive operation (roadmap Phase 6, 6.4g).

    Restores the conffiles of *packages* from the most recent pre-purge
    backup that contains them — the backup the purge itself wrote — which
    is what "undo" means for a conffile purge. The backup is resolved
    root-side from the root-owned backup root, so no user-writable setting
    decides where root reads from (S-2). Best-effort: a conffile outside
    the allowlist, or a backup already pruned by retention, is reported as
    skipped instead of failing the operation.
    """
    packages = request["packages"]

    backup_dir = residual._find_latest_backup_with_packages(packages)
    if backup_dir is None:
        return {
            "ok": False,
            "message": (
                "No previous backup available to undo for package(s): "
                + ", ".join(packages)
                + "\nNothing to do."
            ),
        }
    backup_dir, error = _resolve_purge_backup(backup_dir)
    if backup_dir is None:
        return {"ok": False, "message": error}

    return _restore_conffiles_from_backup(backup_dir, packages)

def handle_remove_snap(request, stream):
    snap = shutil.which("snap")
    if not snap:
        return {"ok": False, "message": "snap is not available."}
    results = []
    ok_all = True
    for package in request["packages"]:
        if getattr(stream, "cancelled", False):
            break
        result = _run_streaming(
            stream, [snap, "remove", "--", package], uses_apt=False
        )
        results.append((package, result.success))
        ok_all = ok_all and result.success
        # One outcome per snap: the caller labels each app with its own
        # result instead of the group's worst case. A run the user
        # cancelled emits nothing, so the caller can still call it
        # cancelled rather than failed.
        if not getattr(result, "cancelled", False):
            _emit_package_result(
                stream,
                package,
                result.success,
                (
                    "Removed."
                    if result.success
                    else describe_exit(
                        result.returncode, result.output, "Snap removal"
                    )
                ),
            )
    message = "\n".join(
        f"{'OK' if success else 'FAILED'} {package}"
        for package, success in results
    )
    return {"ok": ok_all, "message": message}


def handle_remove_snap_revision(request, stream):
    """Delete the confirmed superseded revisions (roadmap §14 N-10).

    ``snap remove --revision`` is snapd's own command for this — the
    active revision is snapd's to protect, and no hand of ours ever
    touches ``/var/lib/snapd``. Every pair was shape-checked and bound
    into the confirmed plan on arrival; here the live disabled list is
    re-read as root, so a revision that became active (or vanished)
    since the preview refuses before the first removal runs.
    """
    snap = shutil.which("snap")
    if not snap:
        return {"ok": False, "message": "snap is not available."}
    pairs = list(request["packages"])
    try:
        disabled = snap_revisions.list_disabled()
    except OSError as error:
        return {
            "ok": False,
            "message": f"Disabled Snap revisions could not be listed: {error}",
        }
    still_disabled = {
        snap_revisions.pair(name, revision) for name, revision in disabled
    }
    ok, message = check_snap_revision_plan(
        request["plan"], pairs, still_disabled
    )
    if not ok:
        return {"ok": False, "message": message}

    results = []
    ok_all = True
    for token in pairs:
        name, revision = snap_revisions.split_pair(token)
        result = _run_streaming(
            stream,
            [snap, "remove", f"--revision={revision}", "--", name],
            uses_apt=False,
        )
        ok_all = ok_all and result.success
        results.append((token, result.success))
    message = "\n".join(
        f"{'OK' if success else 'FAILED'} {token}"
        for token, success in results
    )
    return {"ok": ok_all, "message": message}


def handle_snap_update(request, stream):
    """Refresh snaps as root; `snap refresh` refuses a normal user (G-06)."""
    snap = shutil.which("snap")
    if not snap:
        return {"ok": False, "message": "snap is not available."}
    command = [snap, "refresh", "--", *request["packages"]]
    result = _run_streaming(stream, command, uses_apt=False)
    # ASYNC-1: a sentence, never snap's raw output.
    return {
        "ok": result.success,
        "message": (
            "Updated."
            if result.success
            else describe_exit(result.returncode, result.output, "Snap update")
        ),
    }


def handle_snap_install(request, stream):
    """Install snaps as root (restore, roadmap §6.3); one snap per call.

    ``snap install`` names a single snap, so the confirmed set runs as a
    sequence; the first failure stops the run (fail loudly, the summary
    says what happened) and the set is bound to the confirmed plan.
    """
    snap = shutil.which("snap")
    if not snap:
        return {"ok": False, "message": "snap is not available."}
    packages = request["packages"]
    if sorted(packages) != sorted(request["plan"].package_ids):
        return {"ok": False, "message": "Install set no longer matches the confirmed plan."}

    installed = 0
    for package in packages:
        result = _run_streaming(
            stream, [snap, "install", "--", package], uses_apt=False
        )
        if not result.success:
            # ASYNC-1: mapped sentence, never snap's raw output.
            message = describe_exit(
                result.returncode, result.output, f"Snap install ({package})"
            )
            if installed:
                message = (
                    f"Installed {installed} snap(s) before this failure: "
                    f"{message}"
                )
            return {"ok": False, "message": message}
        installed += 1
    return {"ok": True, "message": "Installed."}


def handle_install_flatpak_system(request, stream):
    """Install Flatpak apps into the system scope as root (roadmap §6.3).

    User-scope installs stay unprivileged in the client; only the system
    scope needs the helper, symmetric to ``remove-flatpak-system``.
    """
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return {"ok": False, "message": "flatpak is not available."}
    packages = request["packages"]
    if sorted(packages) != sorted(request["plan"].package_ids):
        return {"ok": False, "message": "Install set no longer matches the confirmed plan."}
    command = [
        flatpak, "install", "-y", "--system", "--noninteractive",
        "--", *packages,
    ]
    result = _run_streaming(stream, command, uses_apt=False)
    # ASYNC-1: a sentence, never flatpak's raw output.
    return {
        "ok": result.success,
        "message": (
            "Installed."
            if result.success
            else describe_exit(result.returncode, result.output, "Flatpak install")
        ),
        "returncode": result.returncode,
    }


def handle_remove_flatpak_system(request, stream):
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return {"ok": False, "message": "flatpak is not available."}
    installation = request.get("installation", "system")
    scope = ["--system"] if installation == "system" else [f"--installation={installation}"]
    # One ref per run with its own outcome: flatpak resolves every ref
    # before uninstalling, so one unknown ref would otherwise cancel the
    # whole group's removal.
    results = []
    ok_all = True
    for package in request["packages"]:
        if getattr(stream, "cancelled", False):
            break
        result = _run_streaming(
            stream,
            [flatpak, "uninstall", "-y", *scope, "--", package],
            uses_apt=False,
        )
        results.append((package, result.success))
        ok_all = ok_all and result.success
        if not getattr(result, "cancelled", False):
            _emit_package_result(
                stream,
                package,
                result.success,
                (
                    "Removed."
                    if result.success
                    else describe_exit(
                        result.returncode, result.output, "Flatpak removal"
                    )
                ),
            )
    if ok_all and len(results) == len(request["packages"]):
        message = "Removed."
    else:
        message = "\n".join(
            f"{'OK' if success else 'FAILED'} {package}"
            for package, success in results
        )
    # ASYNC-1: a sentence on success; on failure the OK/FAILED lines name
    # the refs (the per-package events carry each reason), never the raw
    # stream.
    return {"ok": ok_all, "message": message}


def handle_apt_autoremove(request, stream):
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}

    returncode, output, actual_removed = _simulate_apt(apt_get, ["autoremove"], [])
    if returncode != 0:
        # ASYNC-1: mapped sentence, not the raw simulation output.
        return {
            "ok": False,
            "message": describe_exit(
                returncode, output, "APT autoremove simulation"
            ),
        }
    ok, message = _critical_apt_gate([], request["plan"], actual_removed)
    if not ok:
        return {"ok": False, "message": message}

    ok, message = _metadata_gate(actual_removed)
    if not ok:
        return {"ok": False, "message": message}

    # S-05: route autoremove through the same helper as every other APT
    # transaction, so it inherits the non-interactive dpkg conffile options
    # instead of prompting (or failing) with stdin closed.
    result = _run_streaming(
        stream, _apt_command(apt_get, ["autoremove"], []), uses_apt=True
    )
    # ASYNC-1: a sentence, never apt's raw output.
    return {
        "ok": result.success,
        "message": (
            "Autoremove finished."
            if result.success
            else describe_exit(result.returncode, result.output, "APT autoremove")
        ),
        "returncode": result.returncode,
    }


def handle_clean_apt(request, stream):
    """Run one built-in package cleaner as root (roadmap §13.4).

    The catalogue is compiled into this process: a request may name a
    rule id, and the rule alone decides what is measured and what is
    deleted — no path, command or age ever arrives from the GUI
    (GHSA-q5ww: user-supplied cleaner definitions must never execute as
    root). Everything is re-measured root-side and bound to the plan the
    user confirmed, so a preview that no longer matches reality refuses
    before a single file goes.
    """
    rule_id = request["packages"][0]
    rule = cleanup_rules.get_rule(rule_id)
    if rule is None:
        return {"ok": False, "message": f"Unknown cleaner: {rule_id!r}."}

    preview = cleanup.system_rule_preview(rule)
    ok, message = check_cleanup_plan(
        request["plan"], rule_id, preview.files, preview.bytes
    )
    if not ok:
        return {"ok": False, "message": message}

    if rule.kind == cleanup_rules.KIND_COMMAND:
        executable = shutil.which(rule.command[0])
        if not executable:
            return {
                "ok": False,
                "message": f"{rule.command[0]} is not available.",
            }
        # apt takes its own locks; holding them here would deadlock the
        # very command we are about to run.
        result = _run_streaming(
            stream, [executable, *rule.command[1:]], uses_apt=True
        )
        message = (
            f"{rule.title} cleaned up."
            if result.success
            else describe_exit(result.returncode, result.output, rule.title)
        )
        return {
            "ok": result.success,
            "message": message,
            "returncode": result.returncode,
        }

    # A walk rule (the APT lists): hold APT's locks across the deletion
    # so a concurrent `apt update` cannot write into a tree we are
    # emptying, and refuse politely when a transaction is already running.
    try:
        with cleanup.hold_apt_lock():
            deleted = cleanup.delete_walk(rule)
    except cleanup.CleanupError as error:
        return {"ok": False, "message": str(error)}

    stream.emit("cleaned", files=deleted.files, bytes=deleted.bytes)
    if deleted.files == 0:
        return {"ok": True, "message": "Nothing to clean up."}
    message = (
        f"Removed {deleted.files} file(s), "
        f"{cleanup.format_bytes(deleted.bytes)}."
    )
    if deleted.capped:
        message += " A safety cap was reached, so more data is still there."
    return {"ok": True, "message": message}


def handle_list_leftovers_system(request, stream):
    """Measure the leftover folders outside every home (roadmap §14 N-9).

    Read-only, but root: other users' homes are not readable by the
    invoking user. Nothing arrives from the request — the roots, the
    registries and the caps are this process's own catalogue, so the
    preview and the later deletion measure with the same code.
    """
    leftovers, warnings = system_leftovers.scan()
    stream.emit(
        "leftovers",
        rows=[
            {
                "path": item.path,
                "kind": item.kind,
                "name": item.name,
                "files": item.files,
                "bytes": item.bytes,
            }
            for item in leftovers
        ],
        warnings=list(warnings),
    )
    if leftovers:
        message = f"{len(leftovers)} leftover folder(s) found."
    else:
        message = "No leftover folders were found outside your home."
    return {"ok": True, "message": message}


def handle_clean_leftovers_system(request, stream):
    """Delete the confirmed system-scope leftovers (roadmap §14 N-9).

    Every path was shape-checked on arrival and bound into the confirmed
    plan; the scan is re-run here, so a folder whose application came
    back — or that never was one — is refused before a single file goes,
    and the amounts must not have grown since the preview.
    """
    paths = list(request["packages"])
    leftovers, _warnings = system_leftovers.scan()
    measured = {item.path: item for item in leftovers}
    unofferable = [path for path in paths if path not in measured]
    if unofferable:
        shown = ", ".join(unofferable[:5])
        more = f" (+{len(unofferable) - 5} more)" if len(unofferable) > 5 else ""
        return {
            "ok": False,
            "message": (
                "These folders are no longer leftovers of uninstalled "
                f"applications: {shown}{more}. Nothing was removed; "
                "preview the cleanup again."
            ),
        }

    selected = [measured[path] for path in paths]
    actual_files = sum(item.files for item in selected)
    actual_bytes = sum(item.bytes for item in selected)
    ok, message = check_leftover_plan(
        request["plan"], paths, actual_files, actual_bytes
    )
    if not ok:
        return {"ok": False, "message": message}

    removed_files = 0
    removed_bytes = 0
    failed = []
    caveats = []
    for item in selected:
        stream.emit("output", line=f"Removing {item.path}...")
        deleted, files, size, note = app_leftovers.clean(item)
        if not deleted:
            failed.append(f"{item.path}: {note}")
            continue
        removed_files += files
        removed_bytes += size
        if note:
            caveats.append(f"{item.path}: {note}")

    summary = (
        f"Removed {len(selected) - len(failed)} folder(s), "
        f"{removed_files} file(s), {cleanup.format_bytes(removed_bytes)}."
    )
    if caveats:
        summary += " Caveats: " + "; ".join(caveats[:3]) + "."
    if failed:
        return {
            "ok": False,
            "message": (
                summary
                + " Failed: "
                + "; ".join(failed[:3])
                + "."
            ),
        }
    return {"ok": True, "message": summary}


def handle_apt_update(request, stream):
    """F-03: refresh the APT package lists as root.

    `apt-get update` writes /var/lib/apt/lists, which only root can do; the
    unprivileged attempt always failed. The update check asks for this
    refresh when the cached lists are old, so it can actually refresh
    instead of only warning about stale data.
    """
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}
    result = _run_streaming(
        stream, _apt_command(apt_get, ["update"], []), uses_apt=True
    )
    # ASYNC-1: unlike the other handlers this one returns the raw run output
    # as a *payload*. Its single consumer (`actions._refresh_apt_lists`)
    # composes the user-facing note and needs the raw text to recognise an
    # old helper's "unknown action" reply and to map the failure through
    # describe_exit(); mapping here as well would wrap the sentence twice.
    return {
        "ok": result.success,
        "message": result.output
        or ("Package lists refreshed." if result.success else "apt-get update failed."),
        "returncode": result.returncode,
    }


def handle_apt_upgrade(request, stream):
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}
    packages = request["packages"]

    returncode, output, actual_removed = _simulate_apt(
        apt_get, ["install", "--only-upgrade"], packages
    )
    if returncode != 0:
        # ASYNC-1: mapped sentence, not the raw simulation output.
        return {
            "ok": False,
            "message": describe_exit(returncode, output, "APT simulation"),
        }
    upgrade_ok, upgrade_message = check_apt_upgrade_plan(actual_removed)
    if not upgrade_ok:
        return {"ok": False, "message": upgrade_message}
    if sorted(packages) != sorted(request["plan"].package_ids):
        return {"ok": False, "message": "Upgrade set no longer matches the confirmed plan."}

    # No metadata gate here: upgrading an essential or important package
    # (bash, coreutils, libc) is routine security work, not a removal risk.
    command = _apt_command(apt_get, ["install", "--only-upgrade"], packages)
    result = _run_streaming(stream, command, uses_apt=True)
    # ASYNC-1: a sentence, never apt's raw output.
    return {
        "ok": result.success,
        "message": (
            "Updated."
            if result.success
            else describe_exit(result.returncode, result.output, "APT upgrade")
        ),
        "returncode": result.returncode,
    }


def handle_apt_install(request, stream):
    """Install repository packages as root (restore, roadmap §6.3).

    The mirror of ``handle_apt_upgrade``: simulate first, refuse any
    removal, bind the executed set to the confirmed plan. A pinned
    ``name=version`` spec is re-simulated here too, so a version that
    disappeared between preview and execution fails loudly instead of
    silently installing a different one (ADR-0003 simulate-to-execute).
    """
    apt_get = shutil.which("apt-get")
    if not apt_get:
        return {"ok": False, "message": "apt-get is not available."}
    packages = request["packages"]

    returncode, output, actual_removed = _simulate_apt(
        apt_get, ["install"], packages
    )
    if returncode != 0:
        # ASYNC-1: mapped sentence, not the raw simulation output.
        return {
            "ok": False,
            "message": describe_exit(returncode, output, "APT simulation"),
        }
    install_ok, install_message = check_apt_install_plan(actual_removed)
    if not install_ok:
        return {"ok": False, "message": install_message}
    if sorted(packages) != sorted(request["plan"].package_ids):
        return {"ok": False, "message": "Install set no longer matches the confirmed plan."}

    # No metadata gate: like an upgrade, installing a named package is a
    # non-destructive operation — the no-removal simulation is the gate.
    command = _apt_command(apt_get, ["install"], packages)
    result = _run_streaming(stream, command, uses_apt=True)
    # ASYNC-1: a sentence, never apt's raw output.
    return {
        "ok": result.success,
        "message": (
            "Installed."
            if result.success
            else describe_exit(result.returncode, result.output, "APT install")
        ),
        "returncode": result.returncode,
    }


def handle_flatpak_update_system(request, stream):
    flatpak = shutil.which("flatpak")
    if not flatpak:
        return {"ok": False, "message": "flatpak is not available."}
    command = [
        flatpak, "update", "-y", "--system", "--noninteractive",
        "--", *request["packages"],
    ]
    result = _run_streaming(stream, command, uses_apt=False)
    # ASYNC-1: a sentence, never flatpak's raw output.
    return {
        "ok": result.success,
        "message": (
            "Updated."
            if result.success
            else describe_exit(result.returncode, result.output, "Flatpak update")
        ),
    }


def _keyring_file_name(repo_url):
    """Deterministic, filesystem-safe name for a repository's keyring."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", repo_url)[:80].strip("._-")
    return f"appector-{stem or 'repo'}.gpg"


def _download_keyring(keyring_url):
    """Fetch a signing key over HTTPS, bounded in size and redirects.

    Returns ``(bytes, None)`` or ``(None, message)``. The key is only
    accepted as a keyring candidate here; the source line that references
    it is written afterwards, so a failed download leaves the previous
    configuration untouched.
    """
    _require(
        APT_SOURCE_URL_RE.match(keyring_url),
        f"Keyring URL must be an HTTPS URL without whitespace: "
        f"{keyring_url!r}",
    )
    try:
        result = subprocess.run(
            [
                "curl",
                "--proto", "=https",
                "--proto-redir", "=https",
                "--max-redirs", "5",
                "--tlsv1.2",
                "--silent",
                "--show-error",
                "--location",
                "--max-time", "30",
                "--", keyring_url,
            ],
            capture_output=True,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"Failed to download keyring from {keyring_url}: {error}"
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        return None, (
            f"Failed to download keyring from {keyring_url}"
            + (f": {detail}" if detail else "")
        )
    payload = result.stdout
    if not payload:
        return None, f"Keyring download from {keyring_url} was empty."
    if len(payload) > KEYRING_MAX_BYTES:
        return None, (
            f"Keyring from {keyring_url} is too large "
            f"({len(payload)} bytes)."
        )
    return payload, None


def handle_enable_apt_repo(request, stream):
    """Enable an APT repository (roadmap Phase 6, item 6.4f).

    Writes one ``sources.list.d`` entry and, when a keyring URL was
    reviewed, its signing key — plan-bound like every mutation, so the
    repository that runs is the repository the plan named. Runs as root
    via pkexec. The URL is re-validated here (it becomes part of a
    root-owned apt configuration, so whitespace and newlines are refused),
    the keyring is downloaded before anything is written, and both files
    are written atomically. A single repository is supported: enabling
    another overwrites ``appector-extra.list``.
    """
    _require(
        request.get("action") == "enable-apt-repo",
        f"Unexpected action: {request.get('action')!r}",
    )

    repo_url = request.get("repo_url")
    _require(
        isinstance(repo_url, str) and APT_SOURCE_URL_RE.match(repo_url),
        f"Repo URL must be an HTTPS URL without whitespace: {repo_url!r}",
    )

    keyring_url = request.get("keyring_url")
    keyring_path = None
    if keyring_url is not None:
        _require(
            isinstance(keyring_url, str) and APT_SOURCE_URL_RE.match(keyring_url),
            f"Keyring URL must be an HTTPS URL without whitespace: "
            f"{keyring_url!r}",
        )
        keyring_path = APT_KEYRINGS_DIR / _keyring_file_name(repo_url)

    keyring_payload = None
    if keyring_path is not None:
        keyring_payload, error = _download_keyring(keyring_url)
        if error is not None:
            return {"ok": False, "message": error}

    try:
        if keyring_payload is not None:
            APT_KEYRINGS_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
            _atomic_write(
                keyring_path, keyring_payload, mode=0o644
            )

        signed_by = (
            f"[signed-by={keyring_path}] " if keyring_path is not None else ""
        )
        repo_line = f"deb {signed_by}{repo_url} stable main\n"
        APT_SOURCES_DIR.mkdir(parents=True, exist_ok=True, mode=0o755)
        _atomic_write(
            APT_SOURCES_DIR / APT_REPO_FILE_NAME,
            repo_line.encode("utf-8"),
            mode=0o644,
        )
    except OSError as error:
        return {"ok": False, "message": f"Could not write repository: {error}"}

    message = f"APT repository {repo_url} enabled."
    if keyring_path is not None:
        message += f" Signing key installed at {keyring_path}."
    return {"ok": True, "message": message}


HANDLERS = {
    "install-deb": handle_install_deb,
    "install-flatpak-ref": handle_install_flatpak_ref,
    "remove-apt": handle_remove_apt,
    "purge-residual": handle_purge_residual,
    "remove-snap": handle_remove_snap,
    "remove-snap-revision": handle_remove_snap_revision,
    "remove-flatpak-system": handle_remove_flatpak_system,
    "apt-autoremove": handle_apt_autoremove,
    "apt-update": handle_apt_update,
    "apt-upgrade": handle_apt_upgrade,
    "flatpak-update-system": handle_flatpak_update_system,
    "snap-update": handle_snap_update,
    "apt-install": handle_apt_install,
    "snap-install": handle_snap_install,
    "install-flatpak-system": handle_install_flatpak_system,
    "restore-conffiles": handle_restore_conffiles,
    "undo-last-operation": handle_undo_last_operation,
    "enable-apt-repo": handle_enable_apt_repo,
    "clean-apt": handle_clean_apt,
    "list-leftovers-system": handle_list_leftovers_system,
    "clean-leftovers-system": handle_clean_leftovers_system,
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def process_request(request, stream=None, authorized_action=None, cancel=None):
    """Validate and execute one request; returns the result event dict.

    ``authorized_action`` is the action pkexec authorized (argv[1] of the
    helper); the request's action must match it, so a request can never
    execute a different, more privileged operation than the one the user
    approved.
    """
    if stream is None:
        stream = sys.stdout
    try:
        if (
            authorized_action is not None
            and request.get("action") not in (None, authorized_action)
        ):
            raise RequestError(
                f"Requested action {request.get('action')!r} does not match "
                f"the authorized action {authorized_action!r}."
            )
        normalized = validate_request(request)
    except RequestError as error:
        result_event = _rejection_event(request, str(error))
        _write_event(stream, result_event)
        return result_event

    nonce = normalized["nonce"]
    # S-04: the stream's first event is the start marker, sequence 1;
    # handler output continues from 2 and the result closes the sequence.
    event_stream = EventStream(stream, nonce, cancel=cancel)
    event_stream.emit("start", action=normalized["action"])

    if cancel is not None and cancel.is_set():
        # The user cancelled before the handler began: do not start work a
        # handler that never streams output would otherwise finish anyway.
        result_event = _result_event(
            nonce,
            event_stream.emitted + 1,
            False,
            "Cancelled before the action started.",
            cancelled=True,
        )
        _journal(normalized["action"], normalized, False)
        _write_event(stream, result_event)
        return result_event

    handler = HANDLERS[normalized["action"]]
    try:
        result = handler(normalized, event_stream)
    except Exception as error:  # a helper crash must still emit a result
        logging.getLogger(__name__).warning(
            "Helper action %s raised: %s",
            normalized["action"],
            error,
            exc_info=True,
        )
        result = {"ok": False, "message": f"Helper error: {error}"}

    cancelled = event_stream.cancelled
    result_event = _result_event(
        nonce,
        event_stream.emitted + 1,
        result.get("ok") and not cancelled,
        result.get("message", ""),
        result.get("returncode"),
        cancelled=cancelled,
    )
    _journal(normalized["action"], normalized, result_event["ok"])
    _write_event(stream, result_event)
    return result_event


def _journal(action, request, ok):
    """S-06: one syslog line per executed handler, at the root side.

    Never raises: losing an audit line must not turn a successful action
    into a failure.
    """
    try:
        package_ids = list(request.get("packages") or [])
        uid = (
            os.environ.get("PKEXEC_UID")
            or os.environ.get("SUDO_UID")
            or str(os.geteuid())
        )
        ids = ""
        if package_ids:
            shown = ",".join(package_ids[:20])
            more = f"+{len(package_ids) - 20}" if len(package_ids) > 20 else ""
            ids = f" packages={len(package_ids)} ids={shown}{more}"
        syslog.openlog("appector-helper", syslog.LOG_PID, syslog.LOG_AUTH)
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"action={action} ok={'yes' if ok else 'no'} uid={uid}{ids}",
        )
    except Exception:
        pass


def _result_event(nonce, seq, ok, message, returncode=None, cancelled=False):
    """Build a result event; a missing nonce is simply omitted."""
    event = {
        "type": "result",
        "seq": seq,
        "ok": bool(ok),
        "message": str(message)[:65536],
    }
    if nonce is not None:
        event["nonce"] = nonce
    if returncode is not None:
        event["returncode"] = returncode
    if cancelled:
        event["cancelled"] = True
    return event


def _rejection_event(request, message):
    """The result for a request rejected before any handler ran.

    S-04: echo the request's nonce when it parsed, so a genuine rejection is
    distinguishable from unrelated output on the helper's stdout.
    """
    nonce = request.get("nonce") if isinstance(request, dict) else None
    if not (isinstance(nonce, str) and NONCE_RE.match(nonce)):
        nonce = None
    return _result_event(nonce, 1, False, f"Rejected: {message}")


def _write_event(stream, event):
    try:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.geteuid() != 0:
        print("appector-helper must run as root (via pkexec).", file=sys.stderr)
        return 1
    if len(argv) != 1:
        print("usage: appector-helper <action>", file=sys.stderr)
        return 2

    try:
        # CANCEL-1: one line holds the request. The client keeps the pipe
        # open afterwards so a cancel message can arrive while a privileged
        # action runs; an older client simply closes it, which ends the
        # watcher below and does not disable anything else.
        raw = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
    except (OSError, ValueError) as error:
        _write_event(sys.stdout, {
            "type": "result",
            "ok": False,
            "message": f"Rejected: could not read the request: {error}",
        })
        return 1
    if len(raw) > MAX_REQUEST_BYTES:
        _write_event(sys.stdout, {
            "type": "result",
            "ok": False,
            "message": "Rejected: request exceeds the 1 MiB limit.",
        })
        return 1
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        _write_event(sys.stdout, {
            "type": "result",
            "ok": False,
            "message": f"Rejected: invalid JSON request: {error}",
        })
        return 1

    request = dict(request)
    request.setdefault("action", argv[0])

    cancel = _watch_stdin_for_cancel()
    result = process_request(
        request, authorized_action=argv[0], cancel=cancel
    )
    return 0 if result.get("ok") else 1


def _watch_stdin_for_cancel():
    """Read `{"cancel": true}` lines while the action runs (CANCEL-1).

    The watcher is a daemon thread reading the same private pipe the client
    wrote the request on; only the caller can write there, so no nonce is
    needed. Malformed lines are ignored, and EOF (an older client that
    closes stdin) simply ends the watcher.
    """
    cancel = threading.Event()

    def watch():
        for raw_line in sys.stdin.buffer:
            try:
                message = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(message, dict) and message.get("cancel") is True:
                cancel.set()
                return

    thread = threading.Thread(
        target=watch, name="appector-helper-cancel", daemon=True
    )
    thread.start()
    return cancel


if __name__ == "__main__":
    raise SystemExit(main())
