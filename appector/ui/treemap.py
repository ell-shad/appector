"""Disk-usage treemap for the storage-health page (roadmap §14 N-11).

One rectangle per application, area proportional to its size, so the
page answers "what eats my 40 GB" at a glance instead of one ranked
line at a time.

Two layers, deliberately separated:

* :func:`layout` is pure arithmetic over ``(label, size)`` pairs and a
  rectangle — no GTK — so the geometry itself is unit-testable: every
  cell fits, no two cells overlap, and the areas add up;
* :class:`Treemap` draws that layout straight in ``do_snapshot`` with
  Gsk nodes (flat cells with a hairline gap, Pango labels), the same
  widget-tree rendering the §13.11 probe rasterises offscreen for
  screenshots — no GL of its own, no textures to keep in sync, crisp
  at any scale factor.

The classic squarified algorithm (Bruls et al.): rows are laid along
the rectangle's shorter side, accepting a row only while the worst
aspect ratio keeps improving — long thin slivers never appear.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Graphene, Gtk, Pango

from ..cleanup import format_bytes

# The chart's natural height: wide enough for two label lines, short
# enough to stay a glance rather than a second table.
HEIGHT = 240

# A one-pixel gutter between cells; flat cells still read as separate
# blocks without the API risk of rounded clips.
GAP = 1.0

# A fixed, colour-blind-friendly cycle: cells are drawn largest first,
# so the biggest apps always carry the same colour run.
_PALETTE = (
    (0.23, 0.44, 0.72),
    (0.16, 0.58, 0.52),
    (0.49, 0.38, 0.68),
    (0.83, 0.50, 0.22),
    (0.72, 0.31, 0.39),
    (0.33, 0.57, 0.30),
    (0.36, 0.52, 0.70),
    (0.62, 0.45, 0.28),
)

# A cell too small for any text is still a cell; below these the label
# would be noise rather than information.
_MIN_LABEL_WIDTH = 44
_MIN_LABEL_HEIGHT = 20
# Two lines (name + size) need this much room; smaller cells get the
# name alone.
_MIN_TWO_LINE_HEIGHT = 42


def _layoutrow(sizes, x, y, dx, dy):
    """One row stacked along the left edge (a vertical strip)."""
    covered = sum(sizes)
    width = covered / dy
    rects = []
    for size in sizes:
        rects.append((x, y, width, size / width))
        y += size / width
    return rects


def _layoutcol(sizes, x, y, dx, dy):
    """One column stacked along the top edge (a horizontal strip)."""
    covered = sum(sizes)
    height = covered / dx
    rects = []
    for size in sizes:
        rects.append((x, y, size / height, height))
        x += size / height
    return rects


def _layout(sizes, x, y, dx, dy):
    if dx >= dy:
        return _layoutrow(sizes, x, y, dx, dy)
    return _layoutcol(sizes, x, y, dx, dy)


def _leftover(sizes, x, y, dx, dy):
    """The rectangle the accepted row did not cover."""
    covered = sum(sizes)
    if dx >= dy:
        width = covered / dy
        return (x + width, y, dx - width, dy)
    height = covered / dx
    return (x, y + height, dx, dy - height)


def _worst_ratio(sizes, x, y, dx, dy):
    """The worst aspect ratio this row would produce."""
    worst = 0.0
    for _rx, _ry, rw, rh in _layout(sizes, x, y, dx, dy):
        if rh <= 0:
            return float("inf")
        ratio = rw / rh
        worst = max(worst, ratio, 1.0 / ratio if ratio else 0.0)
    return worst


def _squarify(sizes, x, y, dx, dy):
    """Recursive squarified placement of *areas* (already in px²)."""
    if not sizes or dx <= 0 or dy <= 0:
        return []
    if len(sizes) == 1:
        return _layout(sizes, x, y, dx, dy)

    index = 1
    while index < len(sizes) and _worst_ratio(
        sizes[:index], x, y, dx, dy
    ) >= _worst_ratio(sizes[: index + 1], x, y, dx, dy):
        index += 1

    current, remaining = sizes[:index], sizes[index:]
    rects = _layout(current, x, y, dx, dy)
    return rects + _squarify(remaining, *_leftover(current, x, y, dx, dy))


def layout(items, rect):
    """Squarified treemap of *items* inside *rect*.

    ``items`` is an iterable of ``(label, size)`` pairs in any order;
    non-positive and unparsable sizes are dropped, the rest are sorted
    largest first. ``rect`` is ``(x, y, width, height)``.

    Returns ``(label, size, x, y, width, height)`` tuples: cells inside
    the rectangle, pairwise disjoint, with areas proportional to their
    sizes (they tile the whole rectangle, up to float rounding).
    """
    x, y, width, height = rect
    if width <= 0 or height <= 0:
        return []

    cleaned = []
    for label, size in items:
        try:
            size = int(size)
        except (TypeError, ValueError):
            continue
        if size > 0:
            cleaned.append((str(label), size))
    if not cleaned:
        return []

    cleaned.sort(key=lambda item: (-item[1], item[0].lower()))
    total = sum(size for _label, size in cleaned)
    scale = (width * height) / total
    areas = [size * scale for _label, size in cleaned]

    cells = _squarify(areas, x, y, width, height)
    return [
        (label, size, cx, cy, cw, ch)
        for (label, size), (cx, cy, cw, ch) in zip(
            cleaned, cells, strict=False
        )
    ]


def cell_color(index):
    """The Gdk.RGBA for the *index*-th largest cell."""
    red, green, blue = _PALETTE[index % len(_PALETTE)]
    color = Gdk.RGBA()
    color.red = float(red)
    color.green = float(green)
    color.blue = float(blue)
    color.alpha = 1.0
    return color


def label_color(index):
    """White or near-black, whichever reads on this cell's colour."""
    red, green, blue = _PALETTE[index % len(_PALETTE)]
    luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    color = Gdk.RGBA()
    if luminance > 0.55:
        color.parse("rgba(0.27, 0.27, 0.27, 1)")
    else:
        color.parse("rgba(1, 1, 1, 1)")
    return color


class Treemap(Gtk.Widget):
    """A chart of ``(label, bytes)`` cells; empty items draw nothing."""

    def __init__(self, items=()):
        super().__init__()
        self._items = []
        self.set_hexpand(True)
        self.set_items(items)

    def get_items(self):
        """The measured pairs, sorted largest first — testable state."""
        return tuple(self._items)

    def set_items(self, items):
        cleaned = []
        for label, size in items:
            try:
                size = int(size)
            except (TypeError, ValueError):
                continue
            if size > 0:
                cleaned.append((str(label), size))
        cleaned.sort(key=lambda item: (-item[1], item[0].lower()))
        if cleaned == self._items:
            return
        self._items = cleaned
        self.queue_resize()
        self.queue_draw()

    def do_measure(self, orientation, _for_size):
        if orientation == Gtk.Orientation.VERTICAL:
            return (HEIGHT, HEIGHT, -1, -1)
        # Horizontal: a chart stretches, but never below a readable sliver.
        return (240, 640, -1, -1)

    def do_snapshot(self, snapshot):
        width = self.get_width()
        height = self.get_height()
        if width <= 1 or height <= 1 or not self._items:
            return

        context = self.get_pango_context()
        cells = layout(self._items, (0.0, 0.0, float(width), float(height)))
        for index, (label, size, x, y, cell_w, cell_h) in enumerate(cells):
            left = x + GAP
            top = y + GAP
            box_w = max(cell_w - 2 * GAP, 1.0)
            box_h = max(cell_h - 2 * GAP, 1.0)
            snapshot.append_color(
                cell_color(index),
                _rect(left, top, box_w, box_h),
            )
            self._snapshot_label(
                snapshot, context, index, label, size, left, top, box_w, box_h
            )

    def _snapshot_label(
        self, snapshot, context, index, label, size, x, y, width, height
    ):
        if width < _MIN_LABEL_WIDTH or height < _MIN_LABEL_HEIGHT:
            return

        two_lines = height >= _MIN_TWO_LINE_HEIGHT
        text = f"{label}\n{format_bytes(size)}" if two_lines else label
        layout_obj = Pango.Layout(context=context)
        layout_obj.set_single_paragraph_mode(False)
        layout_obj.set_ellipsize(Pango.EllipsizeMode.END)
        # Constrain to the cell so a long name ellipsizes instead of
        # spilling into the neighbouring app.
        layout_obj.set_width(max(int((width - 8) * Pango.SCALE), 0))
        layout_obj.set_text(text, -1)

        snapshot.save()
        snapshot.translate(_point(x + 4, y + 3))
        snapshot.append_layout(layout_obj, label_color(index))
        snapshot.restore()


def _rect(x, y, width, height):
    rect = Graphene.Rect()
    rect.init(float(x), float(y), float(width), float(height))
    return rect


def _point(x, y):
    point = Graphene.Point()
    point.init(float(x), float(y))
    return point
