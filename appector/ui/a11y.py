"""Accessible names for icon-only controls (A-01 extraction).

Shared by ``appector/window.py`` and the column controller: GTK
tooltips are not exposed as an accessible name, so an icon-only button
is announced as just "button" without this.
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk


def _set_accessible_label(widget, label):
    """Give an icon-only control a name for screen readers.

    GTK tooltips are not exposed as an accessible name, so an icon-only button
    is announced as just "button" without this.
    """
    try:
        widget.update_property(
            [Gtk.AccessibleProperty.LABEL], [label]
        )
    except Exception:
        # Older GTK bindings may lack the property; the tooltip still helps.
        pass
