#!/usr/bin/env python3
"""Screenshot the real Appector window to a PNG without screenshot tools.

Renders the live widget tree (real widgets, real CSS) through
Gtk.Snapshot -> Gsk.RenderNode -> Gsk.GLRenderer -> Gdk.Texture -> PNG.
No X screenshot utility, no compositor: it also works over SSH with
DISPLAY forwarded and in CI-like environments.

Usage:
    python3 scripts/gtk_snapshot.py [output.png] [bottom]

`bottom` scrolls a scrolled window to its end first (for capturing the
part of a page below the fold).

The default scenario is the storage-health Tools page (§14 N-6), with
`storage_health.collect()` stubbed so the page renders every section
state without scanning the machine. To screenshot another surface,
swap the scenario after `MainWindow(app)` — the snapshot machinery
below is generic (it was also the basis for N-11's treemap).

Gotchas baked in from real use:
* `Gtk.Widget.do_snapshot(window, snapshot)` is an unbound 2-arg call;
* run_async needs a real GLib loop, so the page's measurement runs
  inline (the same trick the test harness uses);
* the collect patch must stay active until after the PNG is written —
  the worker thread calls it later;
* the snapshot is empty until layout has run at least once after the
  render, hence the retry loop;
* the manual MainContext iteration occasionally starves GLib idles
  (the wait loop below then times out): rerun the script, the shipped
  code and tests are unaffected.
"""

import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("DISPLAY", ":0")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="appector-shot-")

# Run from anywhere: the repo root is the package's parent.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Graphene, Gsk, Gtk

from appector import storage_health
from appector.models import AppEntry
from appector.window import MainWindow

OUT = (
    sys.argv[1]
    if len(sys.argv) > 1
    else os.path.join(tempfile.gettempdir(), "appector-storage-health.png")
)
SCROLL_BOTTOM = len(sys.argv) > 2 and sys.argv[2] == "bottom"


def _app(name, manager, package_id, size=None):
    return AppEntry(
        name=name, manager=manager, source="local", package_id=package_id
    )


def _sections():
    """One section per state: rows, informational, empty and error."""
    big = storage_health.HealthRow(
        title="ONLYOFFICE", detail="APT · onlyoffice-desktopeditors",
        meta="1.0 GB", action="details", target=_app(
            "ONLYOFFICE", "APT", "onlyoffice-desktopeditors"),
        size=1_000_000_000,
    )
    left = storage_health.HealthRow(
        title="/home/user/.config/OldEditor", detail="config · 42 file(s)",
        meta="204.5 MB", action="leftovers", target="/x",
        size=204_500_000,
    )
    flat = storage_health.HealthRow(
        title="org.gnome.Platform/x86_64/46", detail="Unused runtime",
        action="flatpak-unused", target="org.gnome.Platform/x86_64/46",
        size=742_000_000,
    )
    snap = storage_health.HealthRow(
        title="core22", detail="Revision 99, 98 — disabled, kept for rollback",
        action="", target="core22",
    )
    dup = storage_health.HealthRow(
        title="Firefox", detail="APT::firefox · Flatpak::org.mozilla.firefox",
        meta="2 installs", action="duplicates", target=None,
    )
    auto = storage_health.HealthRow(
        title="libreoffice-core", detail="Auto-installed dependency nothing needs",
        action="autoremove", target="libreoffice-core",
    )
    return [
        storage_health.HealthSection(
            key="biggest", title="Biggest applications",
            summary="4.9 GB across 68 app(s)", rows=(big, left, flat),
        ),
        storage_health.HealthSection(
            key="snap-disabled", title="Disabled Snap revisions",
            summary="2 revision(s) across 1 snap(s)", rows=(snap,),
        ),
        storage_health.HealthSection(
            key="duplicates", title="Duplicate installs",
            summary="1 group(s)", rows=(dup,),
        ),
        storage_health.HealthSection(
            key="autoremove", title="Orphaned APT packages",
            summary="12 package(s) · 1.4 GB", rows=(auto,),
        ),
        storage_health.HealthSection(
            key="flatpak-unused", title="Unused Flatpak runtimes",
            state="empty", message="No unused runtimes.",
        ),
        storage_health.HealthSection(
            key="leftovers", title="Leftover folders",
            state="error", message="The scan failed: disk unreadable",
        ),
    ]


def _inline_async(task, on_done=None, on_error=None, **kwargs):
    """The run_async contract, executed in-line: worker, then callback."""
    try:
        result = task()
    except Exception as error:
        if on_error is not None:
            on_error(error)
        return None
    if on_done is not None:
        on_done(result)
    return None


def _rendered(page):
    child = page._content.get_first_child()
    while child is not None:
        if isinstance(child, Adw.PreferencesGroup):
            return True
        child = child.get_next_sibling()
    return False


def _snapshot(window):
    """Widget tree -> render node, retrying until layout has run."""
    context = GLib.MainContext.default()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        snapshot = Gtk.Snapshot()
        Gtk.Widget.do_snapshot(window, snapshot)
        node = snapshot.to_node()
        if node is not None:
            return node, context
        context.iteration(False)
        time.sleep(0.05)
    raise SystemExit("empty snapshot (layout never ran?)")


def main():
    app = Adw.Application(
        application_id=f"com.appector.snapshot.t{uuid.uuid4().hex}"
    )
    with patch("appector.ui.controllers.scanning.run_async", Mock()):
        window = MainWindow(app)
        window.populate_apps(
            [
                _app("ONLYOFFICE", "APT", "onlyoffice-desktopeditors"),
                _app("Firefox", "Flatpak", "org.mozilla.firefox"),
            ],
            [],
            flow=window.coordinator.flow,
        )
        window.set_default_size(1100, 1010)

        collect_patcher = patch.object(
            storage_health, "collect", return_value=_sections()
        )
        collect_patcher.start()
        try:
            import appector.ui.controllers.storage_health_page as shp

            shp.run_async = _inline_async
            window.on_storage_health_clicked()
            window.present()

            context = GLib.MainContext.default()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                context.iteration(False)
                if window.get_width() > 100 and _rendered(
                    window.storage_health_page
                ):
                    break
                time.sleep(0.05)
            else:
                raise SystemExit("the page never rendered")

            width, height = window.get_width(), window.get_height()

            if SCROLL_BOTTOM:
                scrolled = window.storage_health_page.page.get_last_child()
                adjustment = scrolled.get_vadjustment()
                # The adjustment's upper settles one allocation late;
                # set, iterate, then set again to the real maximum.
                for _ in range(3):
                    adjustment.set_value(
                        adjustment.get_upper() - adjustment.get_page_size()
                    )
                    for _ in range(10):
                        context.iteration(False)

            node, _context = _snapshot(window)
        finally:
            collect_patcher.stop()

        renderer = Gsk.GLRenderer.new()
        try:
            renderer.realize()
        except TypeError:
            pass
        viewport = Graphene.Rect()
        viewport.init(0.0, 0.0, float(width), float(height))
        try:
            texture = renderer.render_texture(node, viewport)
        finally:
            renderer.unrealize()

        texture.save_to_png(OUT)
        print(f"saved {OUT} ({width}x{height})")


if __name__ == "__main__":
    main()
