"""Snap metadata (snap.yaml + meta/gui) classification (F-05).

Snap's own metadata is the authority for what a snap provides: the `apps:`
block lists the programs it ships, and a GUI app declares a `desktop:` entry
in snap.yaml or ships a visible desktop file under `meta/gui/`. Appector used
name prefixes before this (`gnome-`, `gtk-`, `-fflatpak`, ...), which
misclassified real apps such as `gnome-calculator` and `gnome-text-editor` as
components and hid them from the Apps scope.

Only the subset of YAML that snap.yaml uses is parsed here — an `apps:`
mapping whose entries are mappings of scalar values — so the scanner gains
no YAML dependency. Anything this parser cannot read leaves the snap as a
visible app rather than hiding it, and `read_snap_metadata` returns None when
the file is missing or unreadable.
"""

import re
from dataclasses import dataclass
from pathlib import Path

# Where snapd exposes a snap's metadata. `/snap/<name>/current` is the live
# mount; the var-lib path covers hosts where the mount namespace is not
# visible to an unprivileged process.
SNAP_META_ROOTS = (Path("/snap"), Path("/var/lib/snapd/snap"))

# Snap names are used as path components, so only the characters snapd
# allows are accepted before a path is built.
_SNAP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

_DESKTOP_KEYS = {"desktop"}

# Bound the desktop-file read used only to tell whether a launcher is
# visible; snap meta/gui entries are a few KiB at most.
_MAX_DESKTOP_BYTES = 64 * 1024


@dataclass(frozen=True)
class SnapMetadata:
    """What a snap's snap.yaml declares about its apps."""

    apps: dict
    desktop_entries: tuple[str, ...] = ()

    @property
    def has_apps(self) -> bool:
        return bool(self.apps)

    @property
    def has_desktop_entry(self) -> bool:
        """True when an app declares a desktop launcher or meta/gui ships one."""
        return bool(self.desktop_entries) or any(
            bool(app.get("desktop")) for app in self.apps.values()
        )


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _scalar(stripped):
    _, _, value = stripped.partition(":")
    return value.strip().strip("'\"")


def parse_snap_apps(text: str) -> dict:
    """Parse the `apps:` block of a snap.yaml into {app name: properties}.

    Returns an empty dict when the snap declares no apps (a content or
    runtime snap), which is the signal that it is a component rather than an
    application. Unsupported/odd input degrades to `{}` instead of guessing.
    """
    apps: dict = {}
    in_apps = False
    app_indent = None
    property_indent = None
    current = None

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue

        indent = _indent(line)
        stripped = line.strip()

        if indent == 0:
            # A new top-level key ends the apps block.
            in_apps = stripped == "apps:" or stripped.startswith("apps: ")
            app_indent = None
            property_indent = None
            current = None
            if in_apps:
                inline = stripped.partition(":")[2].strip()
                if inline and inline != "{}":
                    # Flow-style `apps: {..}` is not emitted by snapcraft;
                    # refuse to guess rather than misclassify.
                    return {}
                if inline == "{}":
                    in_apps = False
            continue

        if not in_apps or stripped.startswith("- "):
            continue

        if app_indent is None:
            app_indent = indent
            current = stripped.partition(":")[0].strip().strip("'\"")
            apps[current] = {}
            property_indent = None
            continue

        if indent == app_indent:
            current = stripped.partition(":")[0].strip().strip("'\"")
            apps[current] = {}
            property_indent = None
            continue

        if current is None:
            continue

        if property_indent is None:
            property_indent = indent
        if indent != property_indent:
            # Deeper lists (plugs, sockets, ...) and their items are not
            # properties of the app for this classification.
            continue

        key = stripped.partition(":")[0].strip().strip("'\"")
        if key in _DESKTOP_KEYS:
            apps[current][key] = _scalar(stripped)
        elif key == "daemon":
            apps[current][key] = _scalar(stripped) or "simple"

    return apps


def snap_yaml_path(snap_name: str, roots=None):
    """First readable `<root>/<name>/current/meta/snap.yaml`, or None."""
    if not _SNAP_NAME_RE.fullmatch(str(snap_name or "")):
        return None
    for root in roots if roots is not None else SNAP_META_ROOTS:
        path = Path(root) / snap_name / "current" / "meta" / "snap.yaml"
        if path.is_file():
            return path
    return None


def _desktop_entry_visible(path: Path) -> bool:
    """True when a snap meta/gui .desktop file describes a visible app."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_DESKTOP_BYTES)
    except OSError:
        return False

    in_desktop_entry = False
    values: dict[str, str] = {}
    for raw_line in raw.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            if line == "[Desktop Entry]":
                in_desktop_entry = True
                continue
            if in_desktop_entry:
                break
            continue
        if not in_desktop_entry or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        if key not in values:
            values[key] = value.strip()

    if values.get("type", "").lower() not in {"", "application"}:
        return False
    if values.get("nodisplay", "").lower() in {"true", "1"}:
        return False
    if values.get("hidden", "").lower() in {"true", "1"}:
        return False
    return bool(values.get("exec"))


def _gui_desktop_entries(meta_yaml_path: Path) -> tuple[str, ...]:
    """Visible `.desktop` filenames shipped in the snap's meta/gui dir."""
    gui_dir = meta_yaml_path.parent / "gui"
    try:
        candidates = sorted(
            path for path in gui_dir.glob("*.desktop") if path.is_file()
        )
    except OSError:
        return ()
    return tuple(
        path.name for path in candidates if _desktop_entry_visible(path)
    )


def read_snap_metadata(snap_name: str, roots=None):
    """Read a snap's metadata, or None when it is unavailable.

    A None result means "unknown"; callers keep the snap visible as an app
    instead of treating unknown metadata as evidence of a component.
    """
    path = snap_yaml_path(snap_name, roots)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return SnapMetadata(
        parse_snap_apps(text), desktop_entries=_gui_desktop_entries(path)
    )


def classify_snap(metadata):
    """(category, is_gui_app, details) for a snap's metadata.

    * no apps at all -> a component (runtimes, themes, content snaps);
    * apps with a desktop entry -> a GUI app (from snap.yaml's `desktop:` or
      a visible meta/gui/*.desktop file);
    * only daemon apps and no desktop entry -> a component/service snap;
    * apps without any desktop entry -> a CLI tool, listed with system items;
    * unknown metadata -> a visible app, because guessing wrong here hides
      something the user installed.
    """
    if metadata is None:
        return "Apps", True, "Detected from snap list"
    if not metadata.has_apps:
        return "Component", False, "Snap component (no apps declared)"
    if metadata.has_desktop_entry:
        return "Apps", True, "Detected from snap list"
    if all(app.get("daemon") for app in metadata.apps.values()):
        return (
            "Component",
            False,
            "Snap component (daemon-only; no desktop entry)",
        )
    return "Other", False, "CLI-only snap (no desktop entry)"
