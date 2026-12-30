"""Persisted UI state (A-01 extraction).

Owns the window's ``ui.json``: the path, the tolerant load, the save
(readable audit line instead of a traceback on failure) and the restore
(window size, table layout, view mode).

The table layout is three things:

* **widths** — ``Gtk.ColumnViewColumn.get_fixed_width()`` returns ``-1``
  until something sets it, and a user drag is exactly that moment. Only
  widths ``>= 0`` are saved, so columns the user never touched keep
  sizing to their content on restore (the old attempt stored
  ``get_width()``, which does not exist in GTK 4, and blanket-reading
  ``fixed_width`` would have frozen every content-sized column);
* **visibility** — written by the header's Columns chooser and
  re-applied here, with ``sync_last_column_expand`` so the last visible
  column takes the spare width again;
* **sort** — read back through ``Gtk.ColumnViewSorter`` (primary column
  + order) and restored with ``sort_by_column``, *after* the window has
  applied its default "Name ascending", so a saved sort wins.

Everything is shape-checked: a missing or corrupt key is dropped, and
a column this build does not know is ignored, never fatal.

The window keeps one delegate — ``save_ui_state`` — because the grid
controller persists its view state through it; its own init, map and
restore call sites reroute here directly.
"""

import json

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk

from .._proc import _log_action
from ..paths import write_private_json
from .controllers.columns import STRUCTURAL_COLUMNS

# A saved width at or below 0 is not a width (0 is nonsense, -1 is
# GTK's "never sized" sentinel); the columns controller's own
# MIN_COLUMN_WIDTH guard raises anything too small on application.
MIN_RESTORED_WIDTH = 1


def _valid_dismissed(value):
    """Whether *value* is a usable dismissed scan-problem set.

    The dismissal is ``(failed, missing)`` — two tuples of source names
    in memory, two lists in ui.json. Anything else (a stray string from
    an older build, a truncated file, an empty set) is dropped rather
    than trusted: forgetting a dismissal only costs the user one
    warning, trusting garbage could hide one forever.
    """
    if not (isinstance(value, (tuple, list)) and len(value) == 2):
        return False
    if not all(
        isinstance(part, (tuple, list))
        and all(isinstance(source, str) for source in part)
        for part in value
    ):
        return False
    return any(value)


class UiState:
    """Loads and stores the window's ``ui.json``."""

    def __init__(self, window):
        self.window = window

    def _ui_state_path(self):
        return self.window._state_dir() / "ui.json"

    def load_ui_state(self):
        try:
            path = self._ui_state_path()
            data = json.loads(path.read_text(encoding="utf-8"))

            if isinstance(data, dict):
                return data
        except (OSError, ValueError) as error:
            _log_action(f"UI_STATE_LOAD_FAILED error={error}")

        return {}

    def save_ui_state(self):
        try:
            state = self.load_ui_state()

            try:
                state["window_size"] = [
                    self.window.get_width(),
                    self.window.get_height(),
                ]
            except Exception:
                pass
            state["view_mode"] = self.window.view_mode

            # The dismissed scan warning travels with the window state,
            # so a machine that permanently lacks flatpak/snap does not
            # repeat the same banner on every launch. The value is the
            # problem set that was put away — ``[failed, missing]`` — so
            # a changed problem set still shows.
            dismissed = getattr(
                getattr(self.window, "scanning", None),
                "scan_banner_dismissed",
                None,
            )
            if _valid_dismissed(dismissed):
                state["scan_banner_dismissed"] = [
                    list(part) for part in dismissed
                ]
            else:
                state.pop("scan_banner_dismissed", None)

            # The table layout travels too; both pieces are read from
            # the live widgets, so a stub window without them saves the
            # previous state instead of inventing one.
            columns = self._column_state()
            if columns:
                state["columns"] = columns
            else:
                state.pop("columns", None)

            sort = self._sort_state()
            if sort is not None:
                state["sort"] = sort
            else:
                state.pop("sort", None)

            write_private_json(self._ui_state_path(), state)
        except Exception as error:
            # Saving view state is a convenience, but a failure should not
            # vanish silently: leave an audit line instead of a traceback.
            _log_action(f"UI_STATE_SAVE_FAILED error={error}")

    def _column_state(self):
        """``{key: {"visible": bool, "width": int?}}`` for every column.

        Widths below 0 are GTK's "never sized" sentinel and are left
        out, so those columns keep sizing to their content on restore.
        """
        columns = getattr(self.window, "column_widgets", None)
        if not isinstance(columns, dict) or not columns:
            return {}

        state = {}
        for key, column in columns.items():
            try:
                entry = {"visible": bool(column.get_visible())}
                width = column.get_fixed_width()
            except Exception:
                continue
            if isinstance(width, int) and width >= 0:
                entry["width"] = int(width)
            state[str(key)] = entry
        return state

    def _sort_state(self):
        """``{"column": key|None, "order": "ascending"/"descending"}``.

        The view's ``Gtk.ColumnViewSorter`` is the only place GTK keeps
        both halves; a column outside ``column_widgets`` means the state
        does not describe this window, and the caller drops it.
        """
        view = getattr(self.window, "column_view", None)
        columns = getattr(self.window, "column_widgets", None)
        if view is None or not isinstance(columns, dict) or not columns:
            return None

        try:
            sorter = view.get_sorter()
            if sorter is None:
                return None
            primary = sorter.get_primary_sort_column()
            order = sorter.get_primary_sort_order()
        except Exception:
            return None

        keys = {column: key for key, column in columns.items()}
        if primary is not None and primary not in keys:
            return None

        descending = str(getattr(order, "value_nick", "")) == "descending"
        return {
            "column": keys.get(primary),
            "order": "descending" if descending else "ascending",
        }

    def _restore_columns(self, state):
        """Apply saved visibility/widths; shape problems are dropped."""
        saved = state.get("columns")
        columns = getattr(self.window, "column_widgets", None)
        if not isinstance(saved, dict) or not isinstance(columns, dict):
            return

        changed = False
        for key, entry in saved.items():
            column = columns.get(key)
            if column is None or not isinstance(entry, dict):
                continue  # a column this build does not know

            if isinstance(entry.get("visible"), bool):
                # Structural columns (marked, name) are no longer
                # hideable: a layout saved by an older build must not
                # hide them either.
                visible = entry["visible"] or key in STRUCTURAL_COLUMNS
                try:
                    column.set_visible(visible)
                    changed = True
                except Exception:
                    pass

            width = entry.get("width")
            # bool is an int subclass: ``true`` must not become a width.
            if isinstance(width, int) and not isinstance(width, bool):
                if width >= MIN_RESTORED_WIDTH:
                    try:
                        column.set_fixed_width(width)
                        changed = True
                    except Exception:
                        pass

        if changed:
            try:
                self.window.columns.sync_last_column_expand()
            except Exception:
                pass

    def _restore_sort(self, state):
        """Re-apply the saved sort; runs after the window's default."""
        saved = state.get("sort")
        columns = getattr(self.window, "column_widgets", None)
        view = getattr(self.window, "column_view", None)
        if not isinstance(saved, dict) or not isinstance(columns, dict):
            return
        if view is None:
            return

        order = saved.get("order")
        direction = (
            Gtk.SortType.DESCENDING
            if order == "descending"
            else Gtk.SortType.ASCENDING
        )

        key = saved.get("column")
        if key is None:
            column = None  # sorted by nothing: clear the default
        else:
            column = columns.get(key) if isinstance(key, str) else None
            if column is None:
                return  # unknown column: keep the window's default

        try:
            view.sort_by_column(column, direction)
        except (AttributeError, TypeError):
            # Older GTK without sort_by_column, or a build that refuses
            # an unsorted request: the default stays.
            pass

    def restore_ui_state(self):
        state = self.load_ui_state()

        size = state.get("window_size")

        if isinstance(size, list) and len(size) == 2:
            try:
                self.window.set_default_size(int(size[0]), int(size[1]))
            except Exception:
                pass

        if "show_installed_column" in state:
            # The installed column is always visible now; drop the
            # stale saved value instead of restoring it.
            state.pop("show_installed_column")
            write_private_json(self._ui_state_path(), state)

        # The dismissed scan banner: restored before the first scan can
        # finish, so the same problem set stays hidden from the first
        # frame.
        dismissed = state.get("scan_banner_dismissed")
        controller = getattr(self.window, "scanning", None)
        if controller is not None:
            controller.scan_banner_dismissed = (
                (tuple(dismissed[0]), tuple(dismissed[1]))
                if _valid_dismissed(dismissed)
                else None
            )

        self._restore_columns(state)
        self._restore_sort(state)

    def on_map_once(self, *_args):
        """Re-assert the saved window size the first time the window is shown.

        `restore_ui_state` runs during construction, before the window
        manager has applied its constraints, so the requested size is usually
        ignored. Re-applying it after the first map fixes that.
        """
        if getattr(self.window, "_map_size_applied", False):
            return
        self.window._map_size_applied = True
        GLib.idle_add(self.apply_window_size_on_map)

    def apply_window_size_on_map(self):
        """Apply the stored window size; runs from the main loop."""
        state = self.load_ui_state()
        size = state.get("window_size")

        if not (isinstance(size, list) and len(size) == 2):
            return False

        try:
            width = int(size[0])
            height = int(size[1])
        except (TypeError, ValueError):
            return False

        if width > 0 and height > 0:
            try:
                self.window.set_default_size(width, height)
            except Exception:
                pass
        return False
