"""Batched dpkg metadata lookups for APT risk decisions (S11).

One `dpkg-query -W` call returns Essential/Priority/Section for every
requested package, so `policy.get_removal_risk` can decide from real dpkg
metadata instead of substring heuristics, without per-package subprocesses
(F6).
"""

import os
import subprocess

from .policy import _is_safe_package_id

_METADATA_TIMEOUT = 30


def get_apt_metadata_map(package_ids: list[str]) -> dict[str, dict]:
    """Return ``{name:arch: {"essential": ..., "priority": ..., "section": ...}}``.

    Packages that cannot be queried are simply absent; callers treat a
    missing entry as "no metadata" and fall back to the policy lists.
    """
    valid = [pid for pid in (package_ids or []) if _is_safe_package_id(pid)]
    if not valid:
        return {}

    command = [
        "dpkg-query",
        "-W",
        "-f=${binary:Package}\t${Essential}\t${Priority}\t${Section}\n",
        "--",
        *valid,
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_METADATA_TIMEOUT,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}

    metadata = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[0]:
            continue
        name, essential, priority, section = parts
        metadata[name] = {
            "essential": essential,
            "priority": priority,
            "section": section,
        }
    return metadata


def enrich_apps_with_apt_metadata(apps) -> int:
    """Attach dpkg metadata to every APT entry in ``apps`` (U9).

    One batched query for the whole scan, never one per package. Non-APT
    entries and packages dpkg cannot describe keep an empty mapping, so
    `policy.get_removal_risk` falls back to its exact-name lists exactly as
    before.

    Returns the number of entries that received metadata.
    """
    apt_packages = [
        (app, str(getattr(app, "package_id", "") or "").strip())
        for app in (apps or [])
        if str(getattr(app, "manager", "") or "") == "APT"
    ]
    if not apt_packages:
        return 0

    metadata = get_apt_metadata_map(
        [package_id for _app, package_id in apt_packages if package_id]
    )

    enriched = 0
    for app, package_id in apt_packages:
        app.apt_metadata = metadata.get(package_id) or {}
        if app.apt_metadata:
            enriched += 1
    return enriched


def reverse_dependency_count(_package_id: str) -> int:
    """Placeholder for the reverse-dependency signal from the simulation.

    The removal flows read the dependency cascade directly from the APT
    simulation (the number of extra ``Remv`` lines), which is both cheaper
    and more precise than a separate rdepends query, so this helper exists
    only to document that mapping. It returns -1 meaning "unknown".
    """
    return -1
