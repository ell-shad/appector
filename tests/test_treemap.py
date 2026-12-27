"""Disk-usage treemap (roadmap §14 N-11).

Two layers, one per class:

* :func:`layout` — the squarified geometry as pure arithmetic: cells
  inside the rectangle, pairwise disjoint, tiling it completely, with
  areas proportional to the sizes they represent;
* :class:`Treemap` — the widget: what state it keeps, how it measures,
  and that a real snapshot produces a render node (or none when there
  is nothing to draw), the same probe the §13.11 screenshot tool uses.
"""

import math
import time
import unittest
from unittest import mock

try:
    import gi

    gi.require_version("Gtk", "4.0")

    from gi.repository import GLib, Gtk

    from appector.ui.treemap import HEIGHT, Treemap, layout

    GTK_AVAILABLE = Gtk.init_check()
except Exception:
    GTK_AVAILABLE = False


ITEMS = [
    ("Browser", 3_000_000_000),
    ("Office", 1_200_000_000),
    ("DocSuite", 900_000_000),
    ("GraphicsEditor", 450_000_000),
    ("vim", 12_000_000),
]
TOTAL = sum(size for _label, size in ITEMS)
RECT = (0.0, 0.0, 700.0, 240.0)


@unittest.skipUnless(GTK_AVAILABLE, "Gtk is unavailable")
class LayoutTests(unittest.TestCase):
    """The geometry, independent of any widget."""

    def _rects(self, cells):
        return [(x, y, w, h) for _l, _s, x, y, w, h in cells]

    def test_cells_tile_the_rectangle_with_proportional_areas(self):
        cells = layout(ITEMS, RECT)
        width, height = RECT[2], RECT[3]

        self.assertEqual(len(cells), len(ITEMS))
        total_area = width * height
        for (label, size, _x, _y, w, h), (_l, expected) in zip(
            cells, sorted(ITEMS, key=lambda item: -item[1]), strict=True
        ):
            self.assertEqual(label, _l)
            self.assertEqual(size, expected)
            area = w * h
            want = expected / TOTAL * total_area
            self.assertTrue(
                math.isclose(area, want, rel_tol=1e-6),
                f"{label}: {area} != {want}",
            )
        self.assertTrue(
            math.isclose(
                sum(w * h for _x, _y, w, h in self._rects(cells)),
                total_area,
                rel_tol=1e-9,
            ),
            "the cells must tile the whole rectangle",
        )

    def test_no_cell_escapes_and_no_two_cells_overlap(self):
        cells = layout(ITEMS, RECT)
        _x0, _y0, width, height = RECT

        for cell in cells:
            x, y, w, h = cell[2], cell[3], cell[4], cell[5]
            self.assertGreaterEqual(x, _x0)
            self.assertGreaterEqual(y, _y0)
            self.assertLessEqual(x + w, _x0 + width + 1e-6)
            self.assertLessEqual(y + h, _y0 + height + 1e-6)

        rects = self._rects(cells)
        for index, first in enumerate(rects):
            for other in rects[index + 1:]:
                self.assertFalse(
                    self._overlaps(first, other), f"{first} vs {other}"
                )

    @staticmethod
    def _overlaps(first, second):
        ax, ay, aw, ah = first
        bx, by, bw, bh = second
        return not (
            ax + aw <= bx
            or bx + bw <= ax
            or ay + ah <= by
            or by + bh <= ay
        )

    def test_unusable_sizes_and_rectangles_produce_nothing(self):
        self.assertEqual(layout([], RECT), [])
        self.assertEqual(layout([("a", 0), ("b", -5)], RECT), [])
        self.assertEqual(layout([("a", "junk"), ("b", 7)], RECT), [
            ("b", 7, 0.0, 0.0, RECT[2], RECT[3]),
        ])
        self.assertEqual(layout([("a", 10)], (0.0, 0.0, 0.0, 100.0)), [])
        self.assertEqual(layout([("a", 10)], (0.0, 0.0, 100.0, -4.0)), [])

    def test_one_item_fills_the_rectangle(self):
        cells = layout([("only", 42)], RECT)

        self.assertEqual(len(cells), 1)
        _label, _size, x, y, w, h = cells[0]
        self.assertEqual((x, y), (0.0, 0.0))
        self.assertEqual((w, h), (RECT[2], RECT[3]))

    def test_order_is_largest_first_even_when_given_any_order(self):
        shuffled = list(reversed(ITEMS))
        cells = layout(shuffled, RECT)

        self.assertEqual(
            [cell[0] for cell in cells],
            [label for label, _size in ITEMS],
        )


@unittest.skipUnless(GTK_AVAILABLE, "Gtk is unavailable")
class TreemapWidgetTests(unittest.TestCase):
    """State, measurement and a real snapshot of the widget."""

    def test_items_are_filtered_and_sorted_largest_first(self):
        treemap = Treemap(
            [("small", 5), ("big", 500), ("zero", 0), ("junk", "x")]
        )

        self.assertEqual(treemap.get_items(), (("big", 500), ("small", 5)))

        # Setting the same items again is a no-op, not a redraw loop.
        with mock.patch.object(treemap, "queue_draw") as redraw:
            treemap.set_items([("small", 5), ("big", 500)])
        redraw.assert_not_called()

    def test_a_chart_measures_a_fixed_height_and_stretches(self):
        treemap = Treemap(ITEMS)

        minimum, natural, _min_b, _nat_b = treemap.measure(
            Gtk.Orientation.VERTICAL, -1
        )
        self.assertEqual((minimum, natural), (HEIGHT, HEIGHT))
        self.assertTrue(treemap.get_hexpand())

    def test_a_real_snapshot_produces_a_render_node(self):
        treemap = Treemap(ITEMS)
        window = Gtk.Window()
        window.set_child(treemap)
        window.set_default_size(560, 320)
        window.present()
        self.addCleanup(window.destroy)

        # Layout must have run at least once after the render — the
        # same retry the §13.11 screenshot probe bakes in.
        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5
        while treemap.get_width() <= 1 and time.monotonic() < deadline:
            context.iteration(False)
            time.sleep(0.02)
        self.assertGreater(treemap.get_width(), 1)

        # The vfunc dispatcher is not introspectable in every PyGObject
        # build (and the unbound Gtk.Widget.do_snapshot would call the
        # empty C default); the Python override is the code under test.
        snapshot = Gtk.Snapshot()
        treemap.do_snapshot(snapshot)
        self.assertIsNotNone(snapshot.to_node())

    def test_a_treemap_with_nothing_to_draw_snapshots_to_nothing(self):
        treemap = Treemap([])
        window = Gtk.Window()
        window.set_child(treemap)
        window.set_default_size(560, 320)
        window.present()
        self.addCleanup(window.destroy)

        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5
        while treemap.get_width() <= 1 and time.monotonic() < deadline:
            context.iteration(False)
            time.sleep(0.02)

        snapshot = Gtk.Snapshot()
        treemap.do_snapshot(snapshot)
        self.assertIsNone(snapshot.to_node())


if __name__ == "__main__":
    unittest.main()
