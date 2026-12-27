"""Removal/update plans: binding user consent to the executed transaction (S4).

Every prepare_* flow returns a :class:`Plan` describing the exact package
set the user previewed and confirmed; the matching execute_* flow re-runs
the simulation and refuses to run when reality drifted from the plan.
Nothing may execute a privileged transaction that was not previewed.
"""

import hashlib
import json
from dataclasses import dataclass, field
from collections.abc import Iterable

from .policy import (
    APT_MAX_REMOVALS,
    _base_package_name,
    is_critical_apt_package_name,
)


@dataclass
class Plan:
    """A confirmed transaction between prepare_* and execute_*."""

    action: str
    package_ids: list[str] = field(default_factory=list)
    removed_preview: list[str] = field(default_factory=list)
    text: str = ""
    plan_hash: str = ""
    # P1-C: for an install plan, the full set of packages the reviewed
    # simulation installs or upgrades (the reviewed debs *and* their
    # dependencies). The root side re-simulates against the root-owned
    # copies and refuses on any drift. Empty for removal/upgrade plans,
    # which bind their effects through removed_preview instead.
    effects: list[str] = field(default_factory=list)
    # One-shot consent (post-§14): a preview whose APT cascade exceeds
    # APT_MAX_REMOVALS is no longer a dead end — the confirm dialog names
    # the count and the user may approve it explicitly. The flag is part
    # of the hashed payload, so the root side sees the consent bound to
    # this exact transaction; a fresh plan never carries it.
    cap_override: bool = False

    def __post_init__(self):
        if not self.plan_hash:
            self.plan_hash = self.compute_hash()

    def compute_hash(self) -> str:
        payload = json.dumps(
            {
                "action": self.action,
                "package_ids": sorted(self.package_ids),
                "removed_preview": sorted(self.removed_preview),
                "effects": sorted(self.effects),
                "cap_override": self.cap_override,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def allow_over_cap(self) -> None:
        """Attach explicit consent to exceed ``APT_MAX_REMOVALS``.

        Called at the moment the user accepts an over-cap confirmation;
        the hash is recomputed so the root side validates the consent as
        part of the plan rather than trusting a separate flag.
        """
        self.cap_override = True
        self.plan_hash = self.compute_hash()


def over_cap_warning(count: int) -> str:
    """The Warnings-section sentence for a plan over ``APT_MAX_REMOVALS``.

    The cap became a one-shot override: this sentence travels in the
    confirm dialog while :meth:`Plan.cap_override` (or a plan built with
    it) carries the consent through every re-check, client and root side.
    """
    return (
        f"Over the safety limit: {count} packages would be removed; the "
        f"safety limit is {APT_MAX_REMOVALS}. Review the full list and "
        "confirm to proceed anyway."
    )


def plan_stats(plan: Plan | None) -> tuple[int, int]:
    """The ``(files, bytes)`` a cleanup plan previewed.

    Cleanup plans carry their measurements in ``removed_preview`` as
    ``files:N`` / ``bytes:M`` tokens — the same list every other plan
    uses to describe what disappears, so no new plan field (and no new
    hash input) is needed.
    """
    if plan is None:
        return 0, 0
    files = size = 0
    for token in plan.removed_preview:
        if not isinstance(token, str):
            continue
        field_name, _, value = token.partition(":")
        try:
            amount = int(value)
        except ValueError:
            continue
        if amount < 0:
            continue
        if field_name == "files":
            files = amount
        elif field_name == "bytes":
            size = amount
    return files, size


def check_cleanup_plan(
    plan: Plan | None,
    rule_id: str,
    actual_files: int,
    actual_bytes: int,
) -> tuple[bool, str]:
    """Plan gate for a cleanup execution (S4, roadmap §13.3 item 6).

    The rule's own parameters are compile-time constants the helper
    shares, so what has to be bound is the rule's identity and the
    amounts the user previewed. The root side re-measures and refuses
    when the target grew in either dimension: something changed after
    the confirm, and the user must see the new numbers first.
    """
    if plan is None:
        return False, (
            "A cleanup plan from a preview is required. Preview the "
            "cleanup again and confirm the plan before executing it."
        )
    if plan.action != "cleanup":
        return False, (
            f"Plan action {plan.action!r} does not match a cleanup."
        )
    identities = [item for item in plan.package_ids if item == rule_id]
    if len(identities) != 1 or len(plan.package_ids) != 1:
        return False, (
            "The confirmed plan is for a different cleaner; preview the "
            "cleanup again."
        )

    planned_files, planned_bytes = plan_stats(plan)
    if actual_files > planned_files or actual_bytes > planned_bytes:
        return False, (
            "The previewed data changed while you were confirming it — "
            f"it now holds {actual_files} file(s) and {actual_bytes} bytes "
            f"instead of {planned_files} file(s) and {planned_bytes} bytes. "
            "Nothing was removed; preview the cleanup again."
        )
    return True, ""


def check_leftover_plan(
    plan: Plan | None,
    paths: list[str] | tuple[str, ...],
    actual_files: int,
    actual_bytes: int,
) -> tuple[bool, str]:
    """Plan gate for a system-scope leftover deletion (S4, §14 N-9).

    Here the *set* has to be bound, not only the amounts: a cleanup
    catalogue rule fixes what may be deleted by its identity, while a
    leftover deletion is an explicit list of folders the user ticked.
    The root side re-measures and refuses when the confirmed set no
    longer matches the request or the folders grew in either dimension.
    """
    if plan is None:
        return False, (
            "A leftover plan from a preview is required. Preview the "
            "cleanup again and confirm the plan before executing it."
        )
    if plan.action != "cleanup-leftovers":
        return False, (
            f"Plan action {plan.action!r} does not match a leftover "
            "cleanup."
        )
    if set(plan.package_ids) != set(paths):
        return False, (
            "The confirmed plan does not match the folders being "
            "removed; preview the cleanup again."
        )

    planned_files, planned_bytes = plan_stats(plan)
    if actual_files > planned_files or actual_bytes > planned_bytes:
        return False, (
            "The previewed data changed while you were confirming it — "
            f"it now holds {actual_files} file(s) and {actual_bytes} bytes "
            f"instead of {planned_files} file(s) and {planned_bytes} bytes. "
            "Nothing was removed; preview the cleanup again."
        )
    return True, ""


def removal_grew(planned: Iterable[str], actual: Iterable[str]) -> list[str]:
    """Packages in the re-simulation that the confirmed plan did not contain."""
    planned_set = set(planned or [])
    return sorted(
        package
        for package in (actual or [])
        if package not in planned_set
    )


def check_apt_removal_plan(
    plan: Plan | None,
    package_ids: list[str],
    actual_removed: list[str],
    residual: bool = False,
) -> tuple[bool, str]:
    """Shared policy gate for APT removal executions (S4).

    * a plan is mandatory (consent must exist and be bound to a preview);
    * the executed package set must match the confirmed one;
    * the re-simulation must not have grown beyond the preview;
    * critical packages and the >``APT_MAX_REMOVALS`` cascade still apply,
      the cascade only when the plan does not carry the one-shot
      ``cap_override`` the user bound at confirmation.

    ``residual=True`` is used only by the residual-configuration purge flow,
    where every identity has already been verified (twice, on the root side)
    to be in ``rc`` state: the package is long uninstalled and only leftover
    configuration remains, so purging a "critical" name such as an old
    ``linux-image`` cannot remove a running system component. Plan binding,
    drift/growth checks and the removal cap still apply in that mode.
    """
    if plan is None:
        return False, (
            "A removal plan from a preview is required. Preview the removal "
            "again and confirm the plan before executing it."
        )

    if plan.action not in {
        "remove", "purge", "autoremove", "batch-remove", "batch-purge"
    }:
        return False, f"Plan action {plan.action!r} does not match this operation."

    extra = removal_grew(plan.removed_preview, actual_removed)
    if extra:
        return False, (
            "The APT transaction changed since it was confirmed — the "
            "re-simulation now also removes:\n\n"
            + "\n".join(f"• {name}" for name in extra)
            + "\n\nNothing was removed; preview the removal again."
        )

    missing = [
        package_id
        for package_id in package_ids
        if _base_package_name(package_id)
        not in {_base_package_name(p) for p in actual_removed}
    ]
    if missing:
        return False, (
            "APT no longer confirms removal for:\n\n"
            + "\n".join(f"• {name}" for name in missing)
        )

    if not residual:
        critical = [p for p in actual_removed if is_critical_apt_package_name(p)]
        if critical:
            return False, (
                "Blocked by safety policy.\n\n"
                "APT simulation says the following critical packages would be "
                "removed:\n\n"
                + "\n".join(f"• {name}" for name in critical)
            )

    if len(actual_removed) > APT_MAX_REMOVALS and not plan.cap_override:
        return False, (
            "Blocked by safety policy.\n\n"
            f"APT simulation says {len(actual_removed)} packages would be "
            f"removed; the safety limit is {APT_MAX_REMOVALS}."
        )

    return True, ""


def check_apt_upgrade_plan(actual_removed: list[str]) -> tuple[bool, str]:
    """An update/upgrade must never remove packages (S4)."""
    if actual_removed:
        return False, (
            "Blocked: the upgrade transaction would remove packages "
            "(updates must not remove anything):\n\n"
            + "\n".join(f"• {name}" for name in actual_removed)
        )
    return True, ""


def check_apt_install_plan(actual_removed: list[str]) -> tuple[bool, str]:
    """A restore/install must not remove packages either (roadmap §6.3).

    Installing is the mirror of upgrading here: the root-side helper
    re-simulates before it runs, and a transaction that would take
    anything off the machine is refused — restoring an inventory must
    never become a removal by another name.
    """
    if actual_removed:
        return False, (
            "Blocked: the install transaction would remove packages "
            "(an install must not remove anything):\n\n"
            + "\n".join(f"• {name}" for name in actual_removed)
        )
    return True, ""


def check_snap_revision_plan(
    plan: Plan | None,
    pairs: list[str],
    still_disabled: set[str],
) -> tuple[bool, str]:
    """Plan gate for a disabled-revision removal (S4, §14 N-10).

    The binding is the set: which superseded revisions the confirmation
    showed. The root side has just re-listed them, so a pair that is no
    longer disabled — a revert made it active, a refresh replaced it, a
    removal already ran — refuses the whole request before the first
    ``snap remove`` executes. Snapd would refuse an active revision too;
    refusing here means the user sees one sentence instead of a
    half-finished pass.
    """
    if plan is None:
        return False, (
            "A Snap revision plan from a preview is required. Preview "
            "the cleanup again and confirm the plan before executing it."
        )
    if plan.action != "snap-revision":
        return False, (
            f"Plan action {plan.action!r} does not match a Snap "
            "revision removal."
        )
    if set(plan.package_ids) != set(pairs):
        return False, (
            "The confirmed plan does not match the revisions being "
            "removed; preview the cleanup again."
        )
    gone_or_active = sorted(set(pairs) - still_disabled)
    if gone_or_active:
        shown = ", ".join(gone_or_active[:5])
        more = (
            f" (+{len(gone_or_active) - 5} more)"
            if len(gone_or_active) > 5
            else ""
        )
        return False, (
            "These revisions are no longer disabled — they were "
            f"removed or are in use: {shown}{more}. Nothing was "
            "removed; preview the cleanup again."
        )
    return True, ""
