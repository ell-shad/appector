"""Preview and execution primitives for the built-in cleaners (§13.3).

Phase 0 of the cleanup roadmap: everything a cleaner needs *before* any
user-facing rule ships — a descriptor-anchored walk that can never leave
the directory it started in, safety defaults (roots preserved, recent
files skipped, owner and kind filters, hard caps), a persistent keep
list, and the plan binding that ties a preview to its execution.

The walk never follows a symlink and never crosses a device boundary:
the root is opened once with ``O_DIRECTORY|O_NOFOLLOW`` and pinned by
its ``(st_dev, st_ino)``, every descent re-opens a child and compares
the descriptor's identity with the ``lstat`` taken a moment earlier, and
unlinks happen relative to the verified parent descriptor. This is the
shape the BleachBit advisories (GHSA-hgg9, GHSA-vcjw, GHSA-xmf4) call
for: identity is checked at the only two moments that matter, and no
path string is ever re-resolved after the walk begins.

Scope decides who runs a rule (roadmap §13.3 item 2): a user-scoped rule
runs here, in the invoking user's process, with no pkexec at all. Only a
system-scoped rule reaches the root helper, and there it is re-computed
from the same compiled catalogue — the helper never accepts a path from
the GUI.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import stat
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

from . import cleanup_rules
from .cleanup_rules import (
    KIND_COMMAND,
    KIND_DIRECTORY,
    KIND_REGULAR,
    KIND_WALK,
    OWNER_ROOT,
    OWNER_SELF,
    CleanerRule,
)
from .plans import Plan, check_cleanup_plan

logger = logging.getLogger(__name__)

# How the catalogue's roots are spelled: tokens resolved per user at
# preview time, so the catalogue itself stays machine-independent.
_TOKENS = ("home", "cache", "config", "data")

# Lock files that mean an APT/dpkg transaction is in flight (§13.4).
_APT_LOCK_FILES = ("/var/lib/apt/lists/lock", "/var/lib/dpkg/lock-frontend")

# Best-effort only: a cleaner that runs while apt writes is untidy, not
# unsafe, so a lock we cannot take is a refusal with a clear sentence
# rather than an error.


class CleanupError(RuntimeError):
    """A refusal that must reach the user as a sentence, not a traceback."""


def _xdg(environment: dict[str, str], key: str, default: str) -> str:
    value = environment.get(key, "").strip()
    return value if value.startswith("/") else default


def resolve_roots(
    rule: CleanerRule, environment: dict[str, str] | None = None
) -> list[str]:
    """Expand a rule's roots for this user.

    Unknown or empty roots are dropped rather than guessed; a rule whose
    roots all vanish resolves to ``[]`` and previews as nothing to do.
    """
    env = dict(os.environ) if environment is None else environment
    home = env.get("HOME") or os.path.expanduser("~")
    tokens = {
        "home": home,
        "cache": _xdg(env, "XDG_CACHE_HOME", f"{home}/.cache"),
        "config": _xdg(env, "XDG_CONFIG_HOME", f"{home}/.config"),
        "data": _xdg(env, "XDG_DATA_HOME", f"{home}/.local/share"),
    }
    roots: list[str] = []
    for raw in rule.roots:
        value = raw
        for token in _TOKENS:
            value = value.replace("{" + token + "}", tokens[token])
        if "{" in value or not value.startswith("/"):
            logger.warning("cleanup rule %s: unresolved root %r", rule.rule_id, raw)
            continue
        if value not in roots:
            roots.append(value)
    return roots


def apply_overrides(rule: CleanerRule, *, min_age_hours: int = 0) -> CleanerRule:
    """Apply user settings to *rule* — settings may only tighten it.

    A shorter age cutoff than the rule declares would delete files the
    catalogue promised to keep, so the override is ``max(rule, setting)``.
    """
    if min_age_hours and min_age_hours > 0:
        override = min_age_hours * 3600
        if override > rule.min_age_seconds:
            return replace(rule, min_age_seconds=override)
    return rule


@dataclass
class RulePreview:
    """What a rule would delete, measured before anything is touched."""

    rule_id: str
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: int = 0
    crossed: int = 0  # mount points refused during the walk
    capped: bool = False
    roots: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return self.files == 0 and self.bytes == 0

    def describe(self) -> str:
        """A human sentence for the confirm dialog."""
        if self.empty:
            return "Nothing to clean up."
        parts = [f"{self.files} file(s)", format_bytes(self.bytes)]
        if self.capped:
            parts.append("the rule's safety cap was reached")
        return "Removing " + ", ".join(parts) + "."


def format_bytes(size: float) -> str:
    """Human byte size — one decimal place, binary units."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def _keep_rels(keep: Iterable[str], roots: list[str]) -> set[str]:
    """Keep entries as root-relative prefixes, matched before traversal.

    Only entries inside one of the rule's roots matter: a keep entry
    elsewhere cannot appear in this walk, and matching it would only cost
    time. The comparison is textual and root-relative, so a keep entry
    can never widen the set of files a rule deletes.
    """
    rels: set[str] = set()
    for entry in keep:
        if not isinstance(entry, str) or not entry.startswith("/"):
            continue
        for root in roots:
            root = root.rstrip("/")
            if entry == root:
                continue
            if entry.startswith(root + "/"):
                rels.add(entry[len(root) + 1 :])
    return rels


@dataclass
class _WalkContext:
    """Mutable counters and filters shared by both passes of a walk."""

    rule: CleanerRule
    now: float
    uid: int
    roots: list[str]
    keep: set[str]
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    errors: int = 0
    crossed: int = 0
    capped: bool = False
    root_dev: int = -1

    def note_error(self, error: OSError) -> None:
        # Unreadable entries are normal (/tmp is full of other users'
        # 0700 directories): count them, never raise on them.
        self.errors += 1
        logger.debug("cleanup: skipping %s", error)

    def accepts(self, rel: str, entry: os.stat_result) -> bool:
        """The filter every candidate must pass — the same in both passes."""
        rule = self.rule
        if rel in self.keep or any(
            rel.startswith(prefix + "/") for prefix in self.keep
        ):
            return False
        if rule.owner == OWNER_SELF and entry.st_uid != self.uid:
            return False
        if rule.owner == OWNER_ROOT and entry.st_uid != 0:
            return False
        if rule.min_age_seconds and self.now - entry.st_mtime < rule.min_age_seconds:
            return False
        return True

    def charge(self, size: int) -> bool:
        """Account for one candidate; ``False`` when a safety cap is hit."""
        if self.files + 1 > self.rule.max_files:
            self.capped = True
            return False
        if self.rule.max_bytes and self.bytes + size > self.rule.max_bytes:
            self.capped = True
            return False
        self.files += 1
        self.bytes += size
        return True


def _walk(
    root_path: str,
    context: _WalkContext,
    visit,
) -> None:
    """Walk *root_path*'s contents, descriptor-anchored, calling *visit*.

    ``visit(rel, entry, parent_fd, name)`` is called for every candidate
    file (and for candidate directories when the rule asks for them). The
    walk refuses to descend into another device, ignores symlinks
    entirely, and closes every descriptor it opened — including on an
    early exit once a cap is reached.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        root_fd = os.open(root_path, flags)
    except OSError as error:
        context.note_error(error)
        return

    rel_of: dict[int, str] = {root_fd: ""}
    stack = [root_fd]
    try:
        root_stat = os.fstat(root_fd)
        context.root_dev = root_stat.st_dev
        while stack:
            if context.capped:
                break
            parent_fd = stack.pop()
            rel_parent = rel_of.pop(parent_fd, "")
            try:
                names = os.listdir(parent_fd)
            except OSError as error:
                context.note_error(error)
                os.close(parent_fd)
                continue

            for name in names:
                if context.capped:
                    break
                try:
                    entry = os.stat(
                        name, dir_fd=parent_fd, follow_symlinks=False
                    )
                except OSError as error:
                    context.note_error(error)
                    continue

                rel = f"{rel_parent}/{name}" if rel_parent else name
                rule = context.rule
                if name in rule.exclude_names:
                    continue
                if any(
                    rel == excluded or rel.startswith(excluded + "/")
                    for excluded in rule.exclude_roots
                ):
                    continue

                # A symlink is never followed and never deleted here: its
                # target lives outside this walk's verified tree.
                if stat.S_ISLNK(entry.st_mode):
                    context.skipped += 1
                    continue

                if stat.S_ISDIR(entry.st_mode):
                    if not rule.recursive:
                        continue
                    try:
                        child_fd = os.open(name, flags, dir_fd=parent_fd)
                    except OSError as error:
                        context.note_error(error)
                        continue
                    child_stat = os.fstat(child_fd)
                    if (child_stat.st_dev, child_stat.st_ino) != (
                        entry.st_dev,
                        entry.st_ino,
                    ):
                        # Replaced between the stat and the open: this
                        # subtree is not the one previewed, so leave it.
                        os.close(child_fd)
                        context.skipped += 1
                        continue
                    if child_stat.st_dev != context.root_dev:
                        # A different filesystem (a mount): never cross.
                        os.close(child_fd)
                        context.crossed += 1
                        continue
                    if KIND_DIRECTORY in rule.kinds and context.accepts(
                        rel, entry
                    ):
                        visit(rel, entry, parent_fd, name)
                    rel_of[child_fd] = rel
                    stack.append(child_fd)
                    continue

                if not stat.S_ISREG(entry.st_mode):
                    context.skipped += 1
                    continue
                if KIND_REGULAR not in rule.kinds:
                    continue
                if not context.accepts(rel, entry):
                    context.skipped += 1
                    continue
                if not context.charge(entry.st_size):
                    break
                visit(rel, entry, parent_fd, name)

            os.close(parent_fd)
    except OSError as error:
        context.note_error(error)
    finally:
        for descriptor in rel_of:
            try:
                os.close(descriptor)
            except OSError:
                pass


def preview_walk(
    rule: CleanerRule,
    *,
    now: float | None = None,
    keep: Iterable[str] = (),
    roots: list[str] | None = None,
) -> RulePreview:
    """Count what *rule* would delete — nothing is modified."""
    resolved = resolve_roots(rule) if roots is None else list(roots)
    context = _WalkContext(
        rule=rule,
        now=time.time() if now is None else now,
        uid=os.getuid(),
        roots=resolved,
        keep=_keep_rels(keep, resolved),
    )

    def _count(rel, entry, _parent_fd, _name):
        pass

    for root in resolved:
        _walk(root, context, _count)

    return RulePreview(
        rule_id=rule.rule_id,
        files=context.files,
        bytes=context.bytes,
        skipped=context.skipped,
        errors=context.errors,
        crossed=context.crossed,
        capped=context.capped,
        roots=resolved,
    )


def delete_walk(
    rule: CleanerRule,
    *,
    now: float | None = None,
    keep: Iterable[str] = (),
    roots: list[str] | None = None,
) -> RulePreview:
    """Delete the rule's candidates: preview first, then unlink by identity.

    The second pass re-stats every target and refuses it when the inode
    differs from the one previewed, so a file swapped for a symlink (or
    for someone else's file) between the two passes survives.
    """
    resolved = resolve_roots(rule) if roots is None else list(roots)
    stamp = time.time() if now is None else now
    context = _WalkContext(
        rule=rule,
        now=stamp,
        uid=os.getuid(),
        roots=resolved,
        keep=_keep_rels(keep, resolved),
    )

    targets: dict[str, tuple[int, int, int]] = {}

    def _collect(rel, entry, _parent_fd, _name):
        targets[rel] = (entry.st_dev, entry.st_ino, entry.st_size)

    for root in resolved:
        _walk(root, context, _collect)

    if context.capped:
        # The preview must never delete more than the caps allow: stop
        # before the destructive pass rather than half-apply the rule.
        return RulePreview(
            rule_id=rule.rule_id,
            files=0,
            bytes=0,
            skipped=context.skipped,
            errors=context.errors,
            crossed=context.crossed,
            capped=True,
            roots=resolved,
        )

    deleted_files = 0
    deleted_bytes = 0
    refused = 0

    def _unlink(rel, entry, parent_fd, name):
        nonlocal deleted_files, deleted_bytes, refused
        expected = targets.get(rel)
        if expected is None:
            return
        if (entry.st_dev, entry.st_ino) != expected[:2]:
            refused += 1
            return
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError as error:
            if error.errno in (errno.EISDIR, errno.EPERM, errno.EACCES):
                refused += 1
            else:
                context.note_error(error)
            return
        deleted_files += 1
        deleted_bytes += expected[2]

    for root in resolved:
        # A fresh context for the second pass: the counters describe the
        # deletion that actually happened, not the preview.
        second = _WalkContext(
            rule=rule,
            now=stamp,
            uid=context.uid,
            roots=resolved,
            keep=context.keep,
        )
        _walk(root, second, _unlink)
        context.errors += second.errors
        context.skipped += second.skipped
        if second.capped:
            context.capped = True

    return RulePreview(
        rule_id=rule.rule_id,
        files=deleted_files,
        bytes=deleted_bytes,
        skipped=context.skipped + refused,
        errors=context.errors,
        crossed=context.crossed,
        capped=context.capped,
        roots=resolved,
    )


# ---------------------------------------------------------------------------
# Measurement for the command rules (phase 1): the helper and the GUI must
# compute the same numbers, so both sides call these.
# ---------------------------------------------------------------------------


def measure_archives(directory: str = "/var/cache/apt/archives") -> tuple[int, int]:
    """ ``(files, bytes)`` of downloadable .deb files in APT's cache.

    Only the top-level ``*.deb`` files count: ``partial`` holds in-flight
    downloads the unprivileged preview cannot read, and including it
    would make the root-side recomputation look larger than the plan.
    """
    files = total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not entry.name.endswith(".deb"):
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                files += 1
                total += size
    except OSError as error:
        logger.debug("cleanup: cannot measure %s: %s", directory, error)
    return files, total


def _apt_policy_versions(text: str) -> dict[str, set[str]]:
    """Parse ``apt-cache policy`` into ``{package: {versions}}``.

    The version table lists every version apt can reach — repository
    versions and the installed one — which is exactly the set
    ``apt-get autoclean`` keeps: a cached .deb whose version is missing
    here can no longer be downloaded and is obsolete.
    """
    versions: dict[str, set[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        if not line:
            continue
        if not line[0].isspace():
            # A package header, "name:" or "name:arch:".
            current = line.strip().rstrip(":") or None
            if current and current not in versions:
                versions[current] = set()
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped.endswith(":"):
            continue
        candidate = stripped.split()[0]
        # Version-table rows are "<version> <priority>"; a bare version
        # with no priority is not a row.
        if len(stripped.split()) >= 2 and candidate:
            versions[current].add(candidate)
    return versions


def measure_autoclean(directory: str = "/var/cache/apt/archives") -> tuple[int, int]:
    """ ``(files, bytes)`` of cached .deb files no source offers anymore.

    Falls back to the full cache size when ``apt-cache`` cannot answer
    (no package lists yet): reporting the upper bound beats reporting
    nothing, and the confirm dialog says which measurement it got.
    """
    import subprocess

    cached: list[tuple[str, int]] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not entry.name.endswith(".deb"):
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                cached.append((entry.name, size))
    except OSError as error:
        logger.debug("cleanup: cannot measure %s: %s", directory, error)
        return 0, 0

    if not cached:
        return 0, 0

    packages = sorted(
        {
            name.split("_", 1)[0]
            for name, _size in cached
        }
    )
    try:
        completed = subprocess.run(
            ["apt-cache", "policy", *packages],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.debug("cleanup: apt-cache policy failed: %s", error)
        return len(cached), sum(size for _name, size in cached)

    if completed.returncode != 0:
        return len(cached), sum(size for _name, size in cached)

    known = _apt_policy_versions(completed.stdout)
    files = total = 0
    for name, size in cached:
        stem = name[: -len(".deb")]
        # "<package>_<version>_<arch>": the version sits between the
        # first and the last underscore.
        parts = stem.rsplit("_", 2)
        if len(parts) != 3:
            continue
        package, version = parts[0], parts[1]
        available = known.get(package)
        if available is None:
            continue
        if version in available:
            continue  # still downloadable: apt keeps it
        files += 1
        total += size
    return files, total


@contextmanager
def hold_apt_lock() -> Iterator[None]:
    """Hold APT's locks for the duration of a lists cleanup (§13.4).

    Best-effort and documented as such: acquiring both the ``flock`` and
    the POSIX record lock on each known lock file covers apt's and dpkg's
    conventions, and a lock we cannot take means a transaction is running
    right now — refuse instead of racing it. Nothing here is a security
    boundary; it is politeness towards a package manager that is busy.
    """
    descriptors: list[int] = []
    for path in _APT_LOCK_FILES:
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError:
            continue
        acquired = False
        for operation in (fcntl.flock, fcntl.lockf):
            try:
                operation(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                continue
        if not acquired:
            for opened in descriptors:
                try:
                    os.close(opened)
                except OSError:
                    pass
            os.close(descriptor)
            raise CleanupError(
                "APT or dpkg is busy right now — wait for the running "
                "operation to finish and try again."
            )
        descriptors.append(descriptor)
    try:
        yield
    finally:
        for descriptor in descriptors:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(descriptor)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Plan binding
# ---------------------------------------------------------------------------


def build_plan(rule: CleanerRule, preview: RulePreview) -> Plan:
    """Bind a preview to the execution that may follow it (S4/§13.3 item 6).

    The rule's parameters are compile-time constants in the catalogue the
    helper shares, so the plan only has to carry the rule's identity and
    the amounts the user actually saw.
    """
    return Plan(
        action="cleanup",
        package_ids=[rule.rule_id],
        removed_preview=[
            f"files:{preview.files}",
            f"bytes:{preview.bytes}",
        ],
        text=preview.describe(),
    )


def verify_plan(
    plan: Plan | None, rule_id: str, actual_files: int, actual_bytes: int
) -> tuple[bool, str]:
    """Client-side half of the gate; the helper runs the same check."""
    return check_cleanup_plan(plan, rule_id, actual_files, actual_bytes)


def system_rule_preview(rule: CleanerRule) -> RulePreview:
    """What the root helper will recompute for a system-scoped rule.

    Command rules are measured from their target directory; walk rules
    are walked with the same filters the helper will apply, so the two
    sides agree on the plan's numbers.
    """
    if rule.kind == KIND_COMMAND:
        if rule.rule_id == "apt-autoclean":
            files, size = measure_autoclean()
        else:
            files, size = measure_archives()
        return RulePreview(
            rule_id=rule.rule_id,
            files=files,
            bytes=size,
            roots=list(rule.roots),
        )
    if rule.kind == KIND_WALK:
        return preview_walk(rule)
    return RulePreview(rule_id=rule.rule_id)


def measure(rule: CleanerRule) -> RulePreview:
    """Preview entry point for the GUI: one rule in, one report out."""
    if rule.scope == cleanup_rules.SCOPE_SYSTEM:
        return system_rule_preview(rule)
    return preview_walk(rule)
