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
from .. import app_leftovers
from ..policy import APT_MAX_REMOVALS, can_remove_single, get_removal_risk
from .confirm_dialog import ConfirmPlanDialog
from .dialogs import confirm_flow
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
        # Thin dispatch: _removal_in_progress belongs to start_removal.
        # Setting it here used to trip that guard on its first line, so
        # every click — from any details window, Storage Health's
        # included — returned without ever reaching a removal flow.
        if self._on_remove is not None:
            self._on_remove(self)


class DetailsWindow(DetailsCard):
    """Details card with the removal flows attached."""

    def __init__(self, parent, app):
        super().__init__(parent, app, on_remove=self.start_removal)
        self._parent_window = parent

    # ------------------------------------------------------------
    # Removal entry point
    # ------------------------------------------------------------

    def _finish_flow(self, flow, outcome):
        """Terminal-transition and release the parent's flow (CONCUR-1).

        The details card borrows the main window's coordinator: the gate
        is app-wide, so every path that ends a details flow goes through
        the window's guarded helpers (ownership check, pending refresh).
        A flow of None means no coordinator parent — nothing to end.
        """
        if flow is None:
            return
        self._parent_window._finish_flow(flow, outcome)
        self._parent_window._release_flow(flow)

    def start_removal(self, _dialog=None):
        if self._removal_in_progress:
            return

        # CONCUR-1: one operation app-wide. begin_flow returns None while
        # another flow holds the gate — it has already toasted inline.
        parent = self._parent_window
        flow = None
        if parent is not None and hasattr(parent, "begin_flow"):
            flow = parent.begin_flow("details-removal")
            if flow is None:
                return

        manager = getattr(self.app, "manager", "")

        if manager == "APT":
            self._removal_in_progress = True
            if self.remove_button:
                self.remove_button.set_sensitive(False)
            run_async(
                lambda: self.apt_simulation_worker(flow),
                on_error=lambda error: self._recovery(flow, f"{error}"),
                name="details-apt-preview",
            )
        else:
            self.show_non_apt_confirm(flow)

    def _recovery(self, flow, message):
        """A crashed worker must re-enable the Remove button."""
        self._removal_in_progress = False
        if self.remove_button:
            self.remove_button.set_sensitive(True)
        self._finish_flow(flow, "failed")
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

    def show_non_apt_confirm(self, flow=None):
        name = getattr(self.app, "name", "this app")

        dialog = ConfirmPlanDialog(
            self._parent_window,
            f"Remove {name}?",
            heading="Review what will be removed before continuing.",
            selected=[f"{name} ({getattr(self.app, 'manager', '')})"],
            files_to_delete=self._removal_files(),
            notes=[get_removal_preview(self.app)],
            confirm_label="Remove",
            destructive=True,
            on_confirm=None,  # set below
        )

        on_confirm, connect_closed = confirm_flow(
            self._parent_window,
            flow,
            on_confirmed=lambda: (
                setattr(self, "_removal_in_progress", True),
                setattr(self, "_removal_cancel", CancelToken()),
                setattr(
                    self,
                    "_removal_progress",
                    TaskProgressDialog(
                        self._parent_window,
                        f"Removing {name}",
                        cancel_token=self._removal_cancel,
                        flow=flow,
                    ),
                ),
                (
                    self._parent_window.coordinator.attach_dialog(
                        self._removal_progress
                    )
                    if flow is not None
                    else None
                ),
                flow.start_running() if flow is not None else None,
                self._removal_progress.present(self._parent_window),
                self._removal_progress.set_status(f"Removing {name}…"),
                self.set_can_close(False),
                (
                    self.remove_button.set_sensitive(False)
                    if self.remove_button
                    else None
                ),
                run_async(
                    lambda: self.removal_worker(flow, self._removal_cancel),
                    on_error=lambda error: self._removal_failed(flow, error),
                    name="details-removal",
                ),
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
        dialog.set_disk_estimate_async(
            lambda: get_removal_size_estimate([self.app])
        )
        dialog.present(self._parent_window)

    def removal_worker(self, flow, cancel):
        success, message = execute_removal(
            self.app,
            cancel=cancel.event if cancel is not None else None,
        )
        GLib.idle_add(
            self.on_removal_finished,
            flow,
            success,
            message,
            bool(cancel is not None and cancel.cancelled and not success),
        )

    def _removal_failed(self, flow, error):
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
        self._finish_flow(flow, "failed")
        self.show_result(False, f"The removal failed unexpectedly:\n{error}")
        return False

    # ------------------------------------------------------------
    # APT removal flow
    # ------------------------------------------------------------

    def apt_simulation_worker(self, flow):
        success, message, plan, warnings = prepare_apt_removal(self.app)
        GLib.idle_add(
            self.on_apt_simulation_finished,
            flow,
            success,
            message,
            plan,
            warnings,
        )

    def on_apt_simulation_finished(
        self, flow, success, message, plan=None, warnings=None
    ):
        warnings = warnings or ""
        self._apt_plan = plan
        self._removal_in_progress = False

        if self.remove_button:
            self.remove_button.set_sensitive(True)

        if not success:
            # The preview never reached consent; end the flow that waited
            # behind it (CONCUR-1).
            self._finish_flow(flow, "failed")
            self.show_result(False, message)
            return False

        name = getattr(self.app, "name", "this package")

        # The simulation's bullet list is the exact "also removed" set.
        removed_preview = [
            line[2:] for line in message.splitlines()
            if line.startswith("• ")
        ]

        # One-shot override: only a cascade over the cap is confirmed by
        # name, and pressing that button is what binds the consent to the
        # plan (Plan.allow_over_cap, part of the plan hash) — so a run
        # that never saw this dialog can never execute over the cap.
        over_cap = (
            plan is not None
            and len(plan.removed_preview) > APT_MAX_REMOVALS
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
            # The over-cap plan may only be confirmed by name: the normal
            # "Remove" would hide the safety-limit exception.
            confirm_label=("Remove anyway" if over_cap else "Remove"),
            destructive=True,
            on_confirm=None,  # set below
        )

        on_confirm, connect_closed = confirm_flow(
            self._parent_window,
            flow,
            on_confirmed=lambda: (
                # The destructive button above is the consent; bind it to
                # the plan before anything runs.
                plan.allow_over_cap() if over_cap else None,
                setattr(self, "_removal_in_progress", True),
                self.set_can_close(False),
                (
                    self.remove_button.set_sensitive(False)
                    if self.remove_button
                    else None
                ),
                setattr(self, "_apt_cancel", CancelToken()),
                setattr(
                    self,
                    "_apt_progress",
                    TaskProgressDialog(
                        self._parent_window,
                        f"Removing {name} with APT",
                        cancel_token=self._apt_cancel,
                        flow=flow,
                    ),
                ),
                (
                    self._parent_window.coordinator.attach_dialog(
                        self._apt_progress
                    )
                    if flow is not None
                    else None
                ),
                flow.start_running() if flow is not None else None,
                self._apt_progress.present(self._parent_window),
                self._apt_progress.set_status(f"Removing {name}…"),
                run_async(
                    lambda: self.apt_removal_worker(
                        flow, plan, self._apt_cancel
                    ),
                    on_error=lambda error: self._apt_removal_failed(
                        flow, error
                    ),
                    name="details-apt-removal",
                ),
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
        # U2: the confirm button waits on this estimate like every
        # other plan dialog's — without it the row spun on
        # "Estimating space to be freed…" forever with Remove disabled.
        # The removed set is the simulation's own list.
        dialog.set_disk_estimate_async(
            lambda: get_removal_size_estimate(
                [self.app],
                apt_package_ids=list(
                    getattr(plan, "removed_preview", None) or []
                ),
            )
        )
        dialog.present(self._parent_window)
        return False

    def apt_removal_worker(self, flow, plan, cancel):
        success, message = execute_apt_removal(
            self.app,
            plan=plan,
            cancel=cancel.event if cancel is not None else None,
        )
        GLib.idle_add(
            self.on_removal_finished,
            flow,
            success,
            message,
            bool(cancel is not None and cancel.cancelled and not success),
        )

    def _apt_removal_failed(self, flow, error):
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
        self._finish_flow(flow, "failed")
        self.show_result(False, f"The removal failed unexpectedly:\n{error}")
        return False

    # ------------------------------------------------------------
    # Removal result
    # ------------------------------------------------------------

    def on_removal_finished(self, flow, success, message, cancelled=False):
        self._removal_in_progress = False
        self.set_can_close(True)

        # The flow ends before the dialog closes: a terminal flow is the
        # only state the coordinator will release (CONCUR-1).
        if cancelled:
            self._finish_flow(flow, "cancelled")
        else:
            self._finish_flow(flow, "ok" if success else "failed")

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
            # N-3: the auto-clean pass scans the disk for the removed
            # package's folders, so it runs off the main loop through
            # run_async; the reload and close wait in its completion
            # callback, keeping the old synchronous ordering. The
            # policy lives in app_leftovers.auto_clean_after — this
            # only formats the outcome.
            def auto_clean_task():
                return app_leftovers.auto_clean_after(
                    getattr(self.app, "manager", ""),
                    getattr(self.app, "package_id", ""),
                )

            def finish_after_clean(cleaned):
                if cleaned is not None:
                    folders, files, size, notes = cleaned
                    text = message + (
                        f"\n\nLeftovers removed: {folders} folder(s), "
                        f"{files} file(s), {size} bytes"
                    )
                    for note in notes:
                        text += f"\n  {note}"
                    self.show_result(success, text)

                parent = self._parent_window
                if parent and hasattr(parent, "reload"):
                    GLib.idle_add(parent.reload)
                self.close()

            run_async(
                auto_clean_task,
                on_done=finish_after_clean,
                # A failed pass must still reload and close — the
                # window would otherwise stay open over a removal
                # that already finished (run_async logs the error).
                on_error=lambda _error: finish_after_clean(None),
                name="auto-clean",
            )

        return False

    def show_result(self, success, message):
        GLib.idle_add(self._show_result_idle, success, message)
        return False

    def _show_result_idle(self, success, message):
        try:
            # Parent the result dialog to the main window: a parentless
            # dialog can appear behind it or on the wrong monitor.
            parent = getattr(self, "_parent_window", None)
            # G-09: an Adw alert instead of the mixed Gtk.MessageDialog.
            dialog = Adw.AlertDialog.new(
                "Removal completed" if success else "Removal failed",
                message,
            )
            dialog.add_response("close", "Close")
            dialog.set_default_response("close")
            dialog.set_close_response("close")
            dialog.present(parent)
        except Exception:
            pass
        return False
