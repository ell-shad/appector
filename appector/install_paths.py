"""Install-file classification shared by the GUI dialog and the CLI.

One source of truth for "which bucket does this path belong to":
``.deb``, ``.flatpakref``, ``.flatpak`` (offline bundle), ``.AppImage``
— everything else is unsupported. Kept free of ``gi`` so
:mod:`appector.cli` can classify exactly like the install dialog
without importing GTK (§14 N-7).
"""

from pathlib import Path

# Suffix → bucket name; the buckets are the returned list order below.
_SUFFIX_BUCKETS = {
    ".deb": "deb",
    ".flatpakref": "flatpakref",
    ".flatpak": "bundle",
    ".appimage": "appimage",
}


def classify_install_paths(paths):
    """Sort *paths* into ``(deb, flatpakref, appimage, bundle, unsupported)``.

    Matching is by case-insensitive suffix, so ``Hero.AppImage`` and
    ``hero.flatpak`` land in their buckets. Every returned list keeps
    the input order and the original path values.
    """
    buckets = {
        "deb": [],
        "flatpakref": [],
        "appimage": [],
        "bundle": [],
        "unsupported": [],
    }

    for path in paths:
        bucket = _SUFFIX_BUCKETS.get(Path(path).suffix.lower(), "unsupported")
        buckets[bucket].append(path)

    return (
        buckets["deb"],
        buckets["flatpakref"],
        buckets["appimage"],
        buckets["bundle"],
        buckets["unsupported"],
    )
