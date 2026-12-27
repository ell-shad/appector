"""The changelog pane (roadmap §14 N-12).

An ``Adw.Dialog`` in the species of the details window: a header, one
scrolling monospace body, and an honest status line while the package
manager fetches the text (or explains why it cannot). The fetch runs
through ``run_async`` like every other reader in the UI — the pane
opens instantly and fills when the answer arrives; a failure is
reported inside the pane, never as a lost dialog.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from .. import changelog
from .tasks import run_async


class ChangelogDialog(Adw.Dialog):
    """Fetch and show one update's changelog text."""

    def __init__(self, parent, manager, package_id, scope=None,
                 remote=None, ref=None):
        super().__init__()
        self.set_title(f"Changelog — {package_id}")
        self.set_content_width(680)
        self.set_content_height(560)
        self.set_can_close(True)

        self._manager = manager
        self._package_id = package_id
        self._scope = scope
        self._remote = remote
        self._ref = ref

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        # Adw.HeaderBar has no set_show_title_buttons; enable both sides.
        header.set_show_start_title_buttons(True)
        header.set_show_end_title_buttons(True)
        toolbar.add_top_bar(header)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.set_margin_top(8)
        body.set_margin_bottom(12)
        body.set_margin_start(16)
        body.set_margin_end(16)

        self._status = Gtk.Label(label="Fetching the changelog…", xalign=0)
        self._status.set_wrap(True)
        self._status.add_css_class("dim-label")
        body.append(self._status)

        self._text = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
        )
        self._text.set_left_margin(8)
        self._text.set_right_margin(8)
        self._text.set_top_margin(4)
        self._text.set_bottom_margin(4)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_child(self._text)
        scrolled.set_vexpand(True)
        scrolled.set_policy(
            Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC
        )
        body.append(scrolled)

        toolbar.set_content(body)
        self.set_child(toolbar)

        run_async(
            self._fetch,
            on_done=self._show_text,
            on_error=self._show_error,
            name="changelog-fetch",
        )

    def _fetch(self):
        return changelog.fetch(
            self._manager, self._package_id, self._scope,
            self._remote, self._ref,
        )

    def _show_text(self, text):
        self._status.set_visible(False)
        self._text.get_buffer().set_text(text, -1)

    def _show_error(self, error):
        # The sentence the fetcher wrote for the user is the message;
        # the traceback would be noise in a pane about a changelog.
        self._status.set_label(str(error))
        self._status.add_css_class("error")
        self._text.set_visible(False)


def show_changelog(parent, manager, package_id, scope=None, remote=None,
                   ref=None):
    """Open the pane for one update, anchored to *parent*'s window."""
    dialog = ChangelogDialog(parent, manager, package_id, scope, remote, ref)
    dialog.present(parent)
    return dialog
