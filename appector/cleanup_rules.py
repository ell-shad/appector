"""Built-in cleaner catalogue (roadmap §13.3 — phase 0).

A static declaration of what Appector may clean: scope, roots, file kinds,
age cutoffs, exclusions and caps. The catalogue is compiled into the
program — no rule file is ever read from disk and no rule is ever built
from user input (GHSA-q5ww: user-supplied cleaner definitions executed
commands as root).

Two kinds of rule exist:

``COMMAND``
    A fixed argv the root helper runs verbatim (``apt-get clean`` …).
    There is nothing to walk and nothing to interpolate: the helper
    resolves the binary and runs the exact argument list declared here.

``WALK``
    A set of roots whose *contents* are previewed and deleted. Roots are
    never themselves removed, only their entries (BleachBit #2123), and
    every entry must pass the rule's kind, owner, age and exclusion
    filters before it is a candidate.

Roots may contain the tokens ``{home}``, ``{cache}``, ``{config}`` and
``{data}``, resolved per user at preview time by
:func:`appector.cleanup.resolve_roots`; the catalogue itself stays free
of any machine-specific path.

Which rules the UI exposes is a per-phase decision (§13.4, §13.5); this
module only defines and validates them.
"""

from __future__ import annotations

from dataclasses import dataclass

# Scopes: a user-scoped rule runs as the invoking user with no pkexec at
# all; only a system-scoped rule is ever eligible for a helper action.
SCOPE_USER = "user"
SCOPE_SYSTEM = "system"

# Owner filters for walk rules: only entries owned by the invoking user,
# only entries owned by root, or (used sparingly) either.
OWNER_SELF = "self"
OWNER_ROOT = "root"

KIND_WALK = "walk"
KIND_COMMAND = "command"

# Entry kinds a walk rule may delete. Directories are excluded by
# default: a cleaner removes the *contents* of a tree, never the tree's
# own directories (BleachBit #2123 — deleting a directory root broke
# applications that expected it to exist).
KIND_REGULAR = "regular"
KIND_DIRECTORY = "directory"

# Fixed exclusions shared by rules that walk system temp areas: the IPC
# directories X11/ICE/XIM/font/Test sockets live in, plus systemd's
# private per-service trees (root-owned, but named so no rule ever
# mistakes them for stale data).
TMP_EXCLUDE_NAMES = (
    ".X11-unix",
    ".ICE-unix",
    ".XIM-unix",
    ".font-unix",
    ".Test-unix",
    ".java_uninstall",
    "snap-private-tmp",
)


@dataclass(frozen=True)
class CleanerRule:
    """One built-in cleaning rule.

    Every field is a constant in the catalogue; nothing here is populated
    from a request, a file on disk, or the settings store — parameters
    such as an age cutoff may only *tighten* what the rule declares
    (see :func:`appector.cleanup.apply_overrides`).
    """

    rule_id: str
    title: str
    scope: str
    kind: str
    # WALK: absolute or token roots whose contents are candidates.
    roots: tuple[str, ...] = ()
    # COMMAND: fixed argv, resolved and run by the helper.
    command: tuple[str, ...] = ()
    recursive: bool = True
    # Entries younger than this are never candidates (0 = no cutoff).
    min_age_seconds: int = 0
    owner: str = OWNER_SELF
    # Which entry kinds may be deleted; the roots themselves never are.
    kinds: tuple[str, ...] = (KIND_REGULAR,)
    exclude_names: tuple[str, ...] = ()
    exclude_roots: tuple[str, ...] = ()
    # Hard caps: a rule never walks or deletes more than this, whatever
    # the preview showed (roadmap §13.3 item 4).
    max_files: int = 50_000
    max_bytes: int = 0  # 0 = unlimited
    # True when only root can execute the rule.
    requires_root: bool = False
    summary: str = ""


RULES: dict[str, CleanerRule] = {
    # -- phase 1: package-manager cleanup (§13.4) ----------------------
    "apt-cache": CleanerRule(
        rule_id="apt-cache",
        title="APT package cache",
        scope=SCOPE_SYSTEM,
        kind=KIND_COMMAND,
        command=("apt-get", "clean"),
        requires_root=True,
        summary=(
            "Delete the downloaded .deb files under /var/cache/apt/archives. "
            "Packages stay installed; the files are re-downloaded only if a "
            "package has to be installed again."
        ),
    ),
    "apt-autoclean": CleanerRule(
        rule_id="apt-autoclean",
        title="Obsolete APT package versions",
        scope=SCOPE_SYSTEM,
        kind=KIND_COMMAND,
        command=("apt-get", "autoclean"),
        requires_root=True,
        summary=(
            "Delete only cached .deb files whose version is no longer the "
            "one APT would install, so a downgrade or reinstall can still "
            "find it."
        ),
    ),
    "apt-lists": CleanerRule(
        rule_id="apt-lists",
        title="APT package lists",
        scope=SCOPE_SYSTEM,
        kind=KIND_WALK,
        roots=("/var/lib/apt/lists",),
        owner=OWNER_ROOT,
        exclude_names=("lock",),
        # "partial" holds in-flight downloads; "auxfiles" is apt's own
        # scratch space. Neither is stale data a user asked to remove.
        exclude_roots=("partial", "auxfiles"),
        max_files=20_000,
        requires_root=True,
        summary=(
            "Delete the cached package lists under /var/lib/apt/lists. "
            "They are rebuilt by the next “Update package lists”; until "
            "then Appector and APT show no available updates."
        ),
    ),
    # -- phase 2: user-scoped trash, temp, caches (§13.5) --------------
    "user-trash": CleanerRule(
        rule_id="user-trash",
        title="Trash",
        scope=SCOPE_USER,
        kind=KIND_WALK,
        roots=("{data}/Trash/files", "{data}/Trash/info"),
        owner=OWNER_SELF,
        summary=(
            "Empty your trash: the deleted files and their .trashinfo "
            "records. Files in other users' trash are never touched."
        ),
    ),
    "user-tmp": CleanerRule(
        rule_id="user-tmp",
        title="Temporary files",
        scope=SCOPE_USER,
        kind=KIND_WALK,
        roots=("/tmp", "/var/tmp"),  # noqa: S108 - fixed catalogue roots
        # A minimum age keeps files an application is writing right now
        # out of the candidate set (§13.5: fixed roots, old files only).
        min_age_seconds=6 * 3600,
        owner=OWNER_SELF,
        kinds=(KIND_REGULAR,),
        exclude_names=TMP_EXCLUDE_NAMES,
        max_files=20_000,
        summary=(
            "Delete your own files in /tmp and /var/tmp that have not been "
            "touched for six hours. Directories, sockets and other users' "
            "files are never touched."
        ),
    ),
    "thumbnails": CleanerRule(
        rule_id="thumbnails",
        title="Thumbnail cache",
        scope=SCOPE_USER,
        kind=KIND_WALK,
        roots=("{cache}/thumbnails",),
        owner=OWNER_SELF,
        summary=(
            "Delete the generated picture thumbnails; they are rebuilt the "
            "next time a file manager shows a folder."
        ),
    ),
}


def get_rule(rule_id: str) -> CleanerRule | None:
    """The rule with *rule_id*, or ``None`` — never raises on input."""
    if not isinstance(rule_id, str):
        return None
    return RULES.get(rule_id)


def rules_for_scope(scope: str) -> list[CleanerRule]:
    """Every rule of *scope*, in catalogue order."""
    return [rule for rule in RULES.values() if rule.scope == scope]


def validate_catalogue() -> list[str]:
    """Structural problems in the catalogue — for tests and startup checks.

    The catalogue is code, so a mistake here is a bug rather than an
    attack, but the invariants are cheap to assert and expensive to get
    wrong: unique ids, absolute or token roots, no traversal tokens, no
    unknown scopes/kinds, and a command that is a fixed argv with no
    interpolation.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for rule in RULES.values():
        if rule.rule_id in seen:
            problems.append(f"duplicate rule id {rule.rule_id!r}")
        seen.add(rule.rule_id)
        if rule.scope not in (SCOPE_USER, SCOPE_SYSTEM):
            problems.append(f"{rule.rule_id}: unknown scope {rule.scope!r}")
        if rule.kind not in (KIND_WALK, KIND_COMMAND):
            problems.append(f"{rule.rule_id}: unknown kind {rule.kind!r}")
        if rule.owner not in (OWNER_SELF, OWNER_ROOT):
            problems.append(f"{rule.rule_id}: unknown owner {rule.owner!r}")
        if rule.min_age_seconds < 0:
            problems.append(f"{rule.rule_id}: negative age cutoff")
        if rule.max_files <= 0:
            problems.append(f"{rule.rule_id}: max_files must be positive")
        if rule.kind == KIND_COMMAND:
            if not rule.command:
                problems.append(f"{rule.rule_id}: empty command")
            if any("{" in arg or "}" in arg for arg in rule.command):
                problems.append(f"{rule.rule_id}: command must not interpolate")
            if rule.roots:
                problems.append(f"{rule.rule_id}: command rule has roots")
        else:
            if not rule.roots:
                problems.append(f"{rule.rule_id}: walk rule has no roots")
            for root in rule.roots:
                if not root.startswith("/") and not root.startswith("{"):
                    problems.append(
                        f"{rule.rule_id}: root {root!r} is neither absolute "
                        "nor a catalogue token"
                    )
                if ".." in root.split("/"):
                    problems.append(
                        f"{rule.rule_id}: root {root!r} must not traverse"
                    )
        if rule.requires_root and rule.scope != SCOPE_SYSTEM:
            problems.append(
                f"{rule.rule_id}: only a system rule may require root"
            )
    return problems
