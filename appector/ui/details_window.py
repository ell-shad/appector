"""Redesigned app details window (U9).

Replaces the old grid-in-Gtk.Dialog with an ``Adw.Dialog``:

- a preview card with icon, name, manager pill and version;
- a metadata group (Adw.PreferencesGroup-style rows, selectable values);
- the removal risk as a labelled badge (policy-driven, not a guess);
- for duplicates: exactly which installs the entry collides with;
- the removal preview as its own section, selectable for copying.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from ..actions import (
    execute_apt_removal,
    execute_removal,
    get_removal_preview,
    get_removal_size_estimate,
    prepare_apt_removal,
)
from ..policy import can_remove_single, get_removal_risk
from .confirm_dialog import ConfirmPlanDialog
from .progress_dialog import TaskProgressDialog
from .tasks import CancelToken, run_async

_RISK_CSS = {
    "blocked": "error",
    "high": "error",
    "medium": "warning",
    "low": "success",
    "normal": "",
}

_RISK_LABEL = {
    "blocked": "Blocked by safety policy",
    "high": "High risk",
    "medium": "Medium risk",
    "low": "Low risk",
    "normal": "Normal",
}


def _row(title, value, selectable=True):
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    title_label = Gtk.Label(label=title)
    title_label.set_xalign(0.0)
    title_label.add_css_class("dim-label")
    value_label = Gtk.Label(label=str(value or "—"))
    value_label.set_xalign(1.0)
    value_label.set_hexpand(True)
    value_label.set_wrap(True)
    if selectable:
        value_label.set_selectable(True)
    box.append(title_label)
    box.append(value_label)
    return box


class DetailsCard(Adw.Dialog):
    """App details for one entry (U9)."""

    def __init__(self, parent, app, on_remove=None):
        super().__init__()
        self.set_title(getattr(app, "name", "App details") or "App details")
        self.set_content_width(600)
        self.set_content_height(620)
        self.set_can_close(True)

        self.app = app
        self._on_remove = on_remove
        self._removal_in_progress = False

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        # Adw.HeaderBar has no set_show_title_buttons; enable both sides.
        header.set_show_start_title_buttons(True)
        header.set_show_end_title_buttons(True)
        toolbar.add_top_bar(header)

        if can_remove_single(app):
            remove_button = Gtk.Button(label="Remove…")
            remove_button.add_css_class("destructive-action")
            remove_button.connect("clicked", self.on_remove_clicked)
            header.pack_start(remove_button)
            self.remove_button = remove_button
        else:
            self.remove_button = None

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.set_margin_top(12)
        body.set_margin_bottom(8)
        body.set_margin_start(16)
        body.set_margin_end(16)

        body.append(self._preview_card(app))
        body.append(self._risk_card(app))
        body.append(self._metadata_group(app))
        body.append(self._removal_section(app))

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_child(body)
        scrolled.set_vexpand(True)
        toolbar.set_content(scrolled)
        self.set_child(toolbar)

    # -- cards ------------------------------------------------------------

    def _preview_card(self, app):
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        card.set_margin_top(4)

        icon = getattr(app, "icon", "")
        image = None
        if icon:
            try:
                if "/" in icon or icon.startswith("."):
                    picture = Gtk.Picture.new_for_filename(icon)
                else:
                    picture = Gtk.Image.new_from_icon_name(icon)
                    picture.set_pixel_size(64)
                image = picture
            except Exception:
                image = None
        if image is None:
            image = Gtk.Image.new_from_icon_name(
                "application-x-executable-symbolic"
            )
            try:
                image.set_pixel_size(48)
            except Exception:
                pass

        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        name = Gtk.Label(label=getattr(app, "name", "") or "—")
        name.set_halign(Gtk.Align.START)
        name.add_css_class("title-2")
        name.set_wrap(True)
        title_box.append(name)

        pill_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for text, css in self._pills(app):
            pill = Gtk.Label(label=text)
            pill.add_css_class("pill")
            if css:
                pill.add_css_class(css)
            pill_row.append(pill)
        title_box.append(pill_row)

        card.append(image)
        card.append(title_box)
        return card

    @staticmethod
    def _pills(app):
        pills = []
        manager = str(getattr(app, "manager", "") or "?")
        pills.append((manager, "caption"))
        version = str(getattr(app, "version", "") or "")
        if version:
            pills.append((version, "caption"))
        installed_at = str(getattr(app, "installed_at", "") or "")
        if installed_at:
            pills.append((f"installed {installed_at}", "caption"))
        if getattr(app, "is_duplicate", False):
            pills.append(("duplicate install", "warning"))
        return pills

    def _risk_card(self, app):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        try:
            risk, reason = get_removal_risk(
                app, metadata=getattr(app, "apt_metadata", None)
            )
        except Exception:
            risk, reason = "normal", ""

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        badge = Gtk.Label(label=_RISK_LABEL.get(risk, risk))
        badge.add_css_class("pill")
        css = _RISK_CSS.get(risk, "")
        if css:
            badge.add_css_class(css)
        row.append(badge)
        if reason:
            why = Gtk.Label(label=reason)
            why.set_xalign(0.0)
            why.set_wrap(True)
            why.add_css_class("dim-label")
            row.append(why)
        box.append(row)

        duplicate_with = list(getattr(app, "duplicate_with", []) or [])
        if duplicate_with:
            title = Gtk.Label(label="Also installed as")
            title.set_xalign(0.0)
            title.add_css_class("dim-label")
            box.append(title)
            for entry in duplicate_with:
                label = Gtk.Label(label=f"• {entry}")
                label.set_xalign(0.0)
                label.set_selectable(True)
                box.append(label)
        return box

    @staticmethod
    def _metadata_group(app):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        heading = Gtk.Label(label="Details")
        heading.set_xalign(0.0)
        heading.add_css_class("heading")
        box.append(heading)

        fields = (
            ("Source", getattr(app, "source", "")),
            ("Package ID", getattr(app, "package_id", "")),
            ("Category", getattr(app, "category", "")),
            ("Installed", getattr(app, "installed_at", "") or "Unknown"),
            ("Details", getattr(app, "details", "")),
        )
        for title, value in fields:
            if value:
                box.append(_row(title, value))
        return box

    @staticmethod
    def _removal_section(app):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        heading = Gtk.Label(label="Removal preview")
        heading.set_xalign(0.0)
        heading.add_css_class("heading")
        box.append(heading)

        preview = Gtk.Label(label=get_removal_preview(app))
        preview.set_xalign(0.0)
        preview.set_valign(Gtk.Align.START)
        preview.set_selectable(True)
        preview.set_wrap(True)
        box.append(preview)
        return box

    # -- removal ------------------------------------------------------------

    def on_remove_clicked(self, _button):
        if self._removal_in_progress:
            return
        self._removal_in_progress = True
        try:
            if self._on_remove is not None:
                self._on_remove(self)
        finally:
            self._removal_in_progress = False


class DetailsWindow(DetailsCard):
    """Details card with the removal flows attached."""

    def __init__(self, parent, app):
        super().__init__(parent, app, on_remove=self.start_removal)
        self._parent_window = parent

    # ------------------------------------------------------------
    # Removal entry point
    # ------------------------------------------------------------

    def start_removal(self, _dialog=None):
        if self._removal_in_progress:
            return

        manager = getattr(self.app, "manager", "")

        if manager == "APT":
            self._removal_in_progress = True
            if self.remove_button:
                self.remove_button.set_sensitive(False)
            run_async(
                self.apt_simulation_worker,
                on_error=lambda error: self._recovery(f"{error}"),
                name="details-apt-preview",
            )
        else:
            self.show_non_apt_confirm()

    def _recovery(self, message):
        """A crashed worker must re-enable the Remove button."""
        self._removal_in_progress = False
        if self.remove_button:
            self.remove_button.set_sensitive(True)
        self.show_result(False, f"The removal preview failed:\n{message}")
        return False

    # ------------------------------------------------------------
    # Non-APT removal flow
    # ------------------------------------------------------------

    def _removal_files(self):
        paths = getattr(self.app, "removal_paths", None) or []
        if isinstance(paths, str):
            paths = paths.splitlines()
        return [str(path) for path in paths] or None

    def show_non_apt_confirm(self):
        name = getattr(self.app, "name", "this app")

        def on_confirm():
            self._removal_in_progress = True
            # CANCEL-1: this flow gets the same cancellable dialog as APT
            # removal, so blocking close never leaves the user with a modal
            # they can neither stop nor dismiss.
            self._removal_cancel = CancelToken()
            self._removal_progress = TaskProgressDialog(
                self._parent_window,
                f"Removing {name}",
                cancel_token=self._removal_cancel,
            )
            self._removal_progress.present(self._parent_window)
            self._removal_progress.set_status(f"Removing {name}…")
            self.set_can_close(False)
            if self.remove_button:
                self.remove_button.set_sensitive(False)
            run_async(
                self.removal_worker,
                on_error=self._removal_failed,
                name="details-removal",
            )

        dialog = ConfirmPlanDialog(
            self._parent_window,
            f"Remove {name}?",
            heading="Review what will be removed before continuing.",
            selected=[f"{name} ({getattr(self.app, 'manager', '')})"],
            files_to_delete=self._removal_files(),
            notes=[get_removal_preview(self.app)],
            confirm_label="Remove",
            destructive=True,
            on_confirm=on_confirm,
        )
        dialog.set_disk_estimate_async(
            lambda: get_removal_size_estimate([self.app])
        )
        dialog.present(self._parent_window)

    def removal_worker(self):
        cancel = getattr(self, "_removal_cancel", None)
        success, message = execute_removal(
            self.app,
            cancel=cancel.event if cancel is not None else None,
        )
        GLib.idle_add(
            self.on_removal_finished,
            success,
            message,
            bool(cancel is not None and cancel.cancelled and not success),
        )

    def _removal_failed(self, error):
        """A crashed removal worker must finish its dialog and free the card."""
        progress = getattr(self, "_removal_progress", None)
        if progress is not None:
            progress.finish_failure(error)
            progress.close()
            self._removal_progress = None
        self._removal_in_progress = False
        self.set_can_close(True)
        if self.remove_button:
            self.remove_button.set_sensitive(True)
        self.show_result(False, f"The removal failed unexpectedly:\n{error}")
        return False

    # ------------------------------------------------------------
    # APT removal flow
    # ------------------------------------------------------------

    def apt_simulation_worker(self):
        success, message, plan, warnings = prepare_apt_removal(self.app)
        GLib.idle_add(
            self.on_apt_simulation_finished,
            success,
            message,
            plan,
            warnings,
        )

    def on_apt_simulation_finished(self, success, message, plan=None, warnings=None):
        warnings = warnings or ""
        self._apt_plan = plan
        self._removal_in_progress = False

        if self.remove_button:
            self.remove_button.set_sensitive(True)

        if not success:
            self.show_result(False, message)
            return False

        name = getattr(self.app, "name", "this package")

        # The simulation's bullet list is the exact "also removed" set.
        removed_preview = [
            line[2:] for line in message.splitlines()
            if line.startswith("• ")
        ]

        def on_confirm():
            self._removal_in_progress = True
            # The card cannot be dismissed while its removal runs; its
            # progress dialog cancels first.
            self.set_can_close(False)
            if self.remove_button:
                self.remove_button.set_sensitive(False)
            # CANCEL-1: the single-item APT removal now has the same
            # cancellable progress dialog as the batch flows.
            self._apt_cancel = CancelToken()
            self._apt_progress = TaskProgressDialog(
                self._parent_window,
                f"Removing {name} with APT",
                cancel_token=self._apt_cancel,
            )
            self._apt_progress.present(self._parent_window)
            self._apt_progress.set_status(f"Removing {name}…")
            run_async(
                self.apt_removal_worker,
                on_error=self._apt_removal_failed,
                name="details-apt-removal",
            )

        dialog = ConfirmPlanDialog(
            self._parent_window,
            f"Remove {name} using APT?",
            heading=(
                "APT simulation preview — no changes have been made. "
                "Everything the simulation says will be removed is listed "
                "below; the list is complete and copyable."
            ),
            selected=[name],
            also_removed=[
                entry for entry in removed_preview if entry != name
            ] or None,
            warnings=[warnings] if warnings else None,
            notes=[message],
            confirm_label="Remove",
            destructive=True,
            on_confirm=on_confirm,
        )
        dialog.present(self._parent_window)
        return False

    def apt_removal_worker(self):
        cancel = getattr(self, "_apt_cancel", None)
        success, message = execute_apt_removal(
            self.app,
            plan=getattr(self, "_apt_plan", None),
            cancel=cancel.event if cancel is not None else None,
        )
        GLib.idle_add(
            self.on_removal_finished,
            success,
            message,
            bool(cancel is not None and cancel.cancelled and not success),
        )

    def _apt_removal_failed(self, error):
        """A crashed removal worker must finish its dialog and free the card."""
        progress = getattr(self, "_apt_progress", None)
        if progress is not None:
            progress.finish_failure(error)
            # Closed so a retry cannot stack a second finished modal behind
            # this one.
            progress.close()
            self._apt_progress = None
        self._removal_in_progress = False
        self.set_can_close(True)
        if self.remove_button:
            self.remove_button.set_sensitive(True)
        self.show_result(False, f"The removal failed unexpectedly:\n{error}")
        return False

    # ------------------------------------------------------------
    # Removal result
    # ------------------------------------------------------------

    def on_removal_finished(self, success, message, cancelled=False):
        self._removal_in_progress = False
        self.set_can_close(True)

        progress = getattr(self, "_apt_progress", None)
        if progress is None:
            progress = getattr(self, "_removal_progress", None)
        if progress is not None:
            if cancelled:
                progress.finish_cancelled(message)
            elif success:
                progress.finish_success(message)
            else:
                progress.finish_failure(message)
            # Every terminal outcome closes the modal: the card shows the
            # outcome too, and a retry must not stack finished dialogs.
            progress.close()
            self._apt_progress = None
            self._removal_progress = None

        if success:
            if self.remove_button:
                self.remove_button.set_label("Removed")
                self.remove_button.set_sensitive(False)
        elif self.remove_button:
            self.remove_button.set_sensitive(True)

        self.show_result(success, message)

        if success:
            parent = self._parent_window
            if parent and hasattr(parent, "reload"):
                GLib.idle_add(parent.reload)
            self.close()

        return False

    def show_result(self, success, message):
        GLib.idle_add(self._show_result_idle, success, message)
        return False

    def _show_result_idle(self, success, message):
        try:
            # Parent the result dialog to the main window: a parentless
            # dialog can appear behind it or on the wrong monitor.
            parent = getattr(self, "_parent_window", None)
            dialog = Gtk.MessageDialog(
                transient_for=parent,
                modal=True,
            )
            dialog.set_property(
                "message-type",
                Gtk.MessageType.INFO if success else Gtk.MessageType.ERROR,
            )
            dialog.set_property(
                "text", "Removal completed" if success else "Removal failed"
            )
            dialog.set_property("secondary-text", message)
            dialog.add_button("Close", Gtk.ResponseType.CLOSE)
            dialog.connect("response", lambda d, _r: d.close())
            dialog.present()
        except Exception:
            pass
        return False
