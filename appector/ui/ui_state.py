"""Persisted UI state (A-01 extraction).

Owns the window's ``ui.json``: the path, the tolerant load, the save
(audit line instead of a traceback on failure) and the restore
(window size, column widths, installed-column visibility).

The window keeps one delegate — ``save_ui_state`` — because the grid
controller persists column widths through it; its own init, map and
restore call sites reroute here directly.
"""

import json

from gi.repository import GLib

from .._proc import _log_action
from ..paths import write_private_json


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
        except Exception:
            pass

        return {}

    def save_ui_state(self):
        try:
            state = self.load_ui_state()

            if hasattr(self.window, "column_widgets"):
                widths = {}

                for title, column in self.window.column_widgets.items():
                    try:
                        width = column.get_width()

                        if width > 0:
                            widths[title] = width
                    except Exception:
                        continue

                state["column_widths"] = widths

            try:
                state["window_size"] = [
                    self.window.get_width(),
                    self.window.get_height(),
                ]
            except Exception:
                pass
            state["view_mode"] = self.window.view_mode
            state["show_installed_column"] = bool(
                getattr(self.window, "show_installed_column", False)
            )

            write_private_json(self._ui_state_path(), state)
        except Exception as error:
            # Saving view state is a convenience, but a failure should not
            # vanish silently: leave an audit line instead of a traceback.
            _log_action(f"UI_STATE_SAVE_FAILED error={error}")

    def restore_ui_state(self):
        state = self.load_ui_state()

        size = state.get("window_size")

        if isinstance(size, list) and len(size) == 2:
            try:
                self.window.set_default_size(int(size[0]), int(size[1]))
            except Exception:
                pass

        widths = state.get("column_widths", {})

        if isinstance(widths, dict) and hasattr(self.window, "column_widgets"):
            for title, width in widths.items():
                column = self.window.column_widgets.get(title)

                if column:
                    try:
                        column.set_fixed_width(int(width))
                    except Exception:
                        continue

        shown = state.get("show_installed_column")
        if isinstance(shown, bool):
            self.window.columns._set_installed_column_visible(shown)

            try:
                action = self.window.action_group.lookup_action(
                    "toggle-installed-column"
                )
            except Exception:
                action = None

            if action is not None:
                action.set_state(GLib.Variant.new_boolean(shown))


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
