"""The marked-batch removal workflow (A-01 extraction).

The window used to spread this workflow over seven methods in two regions
— APT dependency preview, the scrollable plan dialog with its purge
choice, execution with its cancel token, and the results bookkeeping.
It lives here now (R2 of the Phase 5 plan: maintenance first, then
removal) and reaches the window only through ``self.window`` for the
shared services: the flow gate, dialogs, confirm helper, marked keys,
reload.

The window keeps ``on_remove_marked_clicked`` as a one-line delegate, so
the action handler and its tests keep one stable entry point.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import GLib, Gtk

from ...actions import (
    CANCELLED_MESSAGE,
    NOT_STARTED_MESSAGE,
    app_key,
    execute_batch_removal,
    get_removal_size_estimate,
    prepare_apt_batch_preview,
)
from ... import app_leftovers, post_removal_report, settings
from ..._proc import _log_action
from ...policy import can_remove, removal_risk_rows
from ..confirm_dialog import ConfirmPlanDialog
from ..dialogs import confirm_flow
from ..progress_dialog import TaskProgressDialog
from ..tasks import CancelToken, run_async


class RemovalController:
    """The marked-batch removal workflow, owned end to end."""

    def __init__(self, window):
        self.window = window
        # Rebound by start_batch_removal, but defined from construction
        # so a completion handler can always read ``cancelled``.
        self._batch_cancel = CancelToken()

    # ------------------------------------------------------------
    # APT batch preview
    # ------------------------------------------------------------

    def apt_batch_prepare_worker(self, flow, dialog, removable):
        preview = prepare_apt_batch_preview(removable)

        GLib.idle_add(
            self.on_apt_batch_prepare_finished,
            flow,
            dialog,
            removable,
            preview,
        )

    def on_apt_batch_prepare_finished(self, flow, dialog, removable, preview):
        # The prepare dialog's job is done either way; the confirm dialog
        # (or the blocked message) takes over from here — so the gate
        # stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if preview:
            blocked_keys = preview.get("blocked_keys", set())

            if blocked_keys:
                removable = [
                    app
                    for app in removable
                    if app_key(app) not in blocked_keys
                ]

            if preview.get("has_apt") and not preview.get("apt_ok"):
                removable = [
                    app
                    for app in removable
                    if getattr(app, "manager", "") != "APT"
                ]

        if not removable:
            lines = []

            if preview and preview.get("preview"):
                lines.append(self.window._shorten_text(preview.get("preview")))

            blocked = preview.get("blocked", []) if preview else []

            if blocked:
                lines.append("")
                lines.append("Blocked/skipped APT apps:")
                lines.append("")

                for name, reason in blocked[:20]:
                    lines.append(f"• {name}: {reason}")

                if len(blocked) > 20:
                    lines.append(f"• …and {len(blocked) - 20} more")

            self.window.show_message(
                "APT batch removal blocked",
                "\n".join(lines) if lines else "APT batch removal was blocked.",
                Gtk.MessageType.WARNING,
            )
            # Nothing ran: the flow ends here and the gate reopens.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)

            return False

        self.show_batch_confirm(removable, preview, flow)

        return False


    # ------------------------------------------------------------
    # Batch removal
    # ------------------------------------------------------------

    def on_remove_marked_clicked(self, button=None):
        # U5: accelerators are evaluated in the capture phase, so the
        # keyboard shortcut must not fire while the user is editing text.
        if self.window.filtering._focus_is_editable():
            return
        marked_entries = self.window.marks.get_marked_entries()
        removable = [app for app in marked_entries if can_remove(app)]

        if not removable:
            self.window.show_toast("No removable marked apps")
            return

        has_apt = any(
            getattr(app, "manager", "") == "APT"
            for app in removable
        )

        # One flow spans preview, consent and execution (CONCUR-1): the
        # gate closes for the whole removal, not per dialog.
        flow = self.window.begin_flow("removal")
        if flow is None:
            return

        if has_apt:
            dialog = TaskProgressDialog(
                self.window, "Preparing removal"
            )
            self.window.coordinator.attach_dialog(dialog)
            dialog.present(self.window)
            dialog.set_status(
                "Checking APT dependencies…"
            )

            run_async(
                lambda: self.apt_batch_prepare_worker(flow, dialog, removable),
                on_error=lambda error: self.window._worker_failed(
                    "APT dependency check", error
                ),
                name="apt-prepare",
            )
        else:
            self.show_batch_confirm(removable, None, flow)

    def show_batch_confirm(self, removable, apt_preview, flow):
        """U1: the batch confirmation is a scrollable plan dialog.

        The dependency cascade ("also removed") is never truncated, the
        buttons can never fall off-screen, and the disk estimate is computed
        by a worker (U2) instead of blocking the GTK thread.
        """
        marked_entries = self.window.marks.get_marked_entries()
        skipped = [app for app in marked_entries if not can_remove(app)]

        selected = [f"{app.name} ({getattr(app, 'manager', '')})" for app in removable]
        if len(selected) > 50:
            selected = [*selected[:50], f"…and {len(removable) - 50} more"]

        # The full cascade, never truncated — this is the part that
        # protects the user.
        also_removed = None
        if apt_preview:
            also_removed = apt_preview.get("removed_packages") or None

        warnings = list(apt_preview.get("warnings", [])) if apt_preview else []
        # One-shot override: the cascade over APT_MAX_REMOVALS is not
        # blocked, but only the destructive "Remove anyway" button below
        # may call Plan.allow_over_cap — consent is bound at the press.
        over_cap = bool(apt_preview and apt_preview.get("over_cap"))
        if skipped:
            warnings.append(
                f"{len(skipped)} marked item(s) were skipped by the safety policy."
            )
        if apt_preview:
            # Items apt's own preview refused never reach the plan. Name them
            # and their reason instead of letting them vanish from the dialog.
            for name, reason in apt_preview.get("blocked", []):
                warnings.append(f"{name} was dropped from the plan: {reason}")

        # Exact file paths for Manual/AppImage deletions.
        files_to_delete = []
        for app in removable:
            if getattr(app, "manager", "") in {"Manual", "AppImage"}:
                paths = getattr(app, "removal_paths", None) or []
                if isinstance(paths, str):
                    paths = paths.splitlines()
                files_to_delete.extend(str(p) for p in paths)

        # The policy's reason travels with each row, so the confirmation can
        # explain a risk instead of only badging it.
        risk_rows = removal_risk_rows(removable)

        notes = []
        if any(getattr(app, "manager", "") == "APT" for app in removable):
            notes.append(
                "Safety reminder: for APT changes, consider creating a "
                "Timeshift or system snapshot before continuing."
            )

        # Purge choice as a proper child widget (U4), not an attribute
        # bolted onto the dialog object.
        extra_widget = None
        has_apt = any(getattr(app, "manager", "") == "APT" for app in removable)
        purge_holder = {}
        if has_apt:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            purge_check = Gtk.CheckButton(
                label="Purge APT configuration files (backup made as root first)"
            )
            purge_check.set_tooltip_text(
                "The helper backs up dpkg-registered configuration files "
                "before purging; if a file cannot be safely backed up, the "
                "purge does not run. The backup is kept in your private "
                "Appector state."
            )
            purge_note = Gtk.Label(
                label=(
                    "A copy is kept under your Appector state directory "
                    "(purge-backups). If any affected configuration file "
                    "cannot be safely copied, the purge is cancelled. This "
                    "backup does not automatically restore files."
                )
            )
            purge_note.set_xalign(0)
            purge_note.set_wrap(True)
            purge_note.add_css_class("dim-label")
            box.append(purge_check)
            box.append(purge_note)
            extra_widget = box
            purge_holder["check"] = purge_check

        apt_package_ids = (
            apt_preview.get("removed_packages", []) if apt_preview else []
        )

        dialog = ConfirmPlanDialog(
            self.window,
            f"Remove {len(removable)} marked apps?",
            heading=(
                "Review the plan below. The list of additional packages is "
                "complete — scroll it, and copy any part of it."
            ),
            selected=selected,
            also_removed=also_removed,
            files_to_delete=files_to_delete or None,
            warnings=warnings or None,
            risk_rows=risk_rows,
            notes=notes or None,
            # An over-cap cascade is confirmed by name, never by the plain
            # button: the Warnings section carries the safety-limit
            # sentence the preview produced.
            confirm_label=("Remove anyway" if over_cap else "Remove"),
            destructive=True,
            on_confirm=None,  # set below
            extra_widget=extra_widget,
        )

        def on_confirmed():
            purge = bool(
                purge_holder.get("check") and purge_holder["check"].get_active()
            )
            # The destructive button above is the consent: bind it to the
            # plan (allow_over_cap folds it into the plan hash) before the
            # worker — and then the root side — ever sees the plan.
            if over_cap and apt_preview and apt_preview.get("plan") is not None:
                apt_preview["plan"].allow_over_cap()
            self.start_batch_removal(removable, purge, apt_preview, flow)

        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=on_confirmed,
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)

        # U2: the size estimate runs in a worker; the dialog starts with a
        # spinner and a disabled confirm button until the estimate lands.
        dialog.set_disk_estimate_async(
            lambda: get_removal_size_estimate(
                removable, apt_package_ids=apt_package_ids
            )
        )
        dialog.present(self.window)

    def start_batch_removal(self, removable, purge, apt_preview, flow):
        """Continuation of the confirmed batch plan."""
        # The remove controls went dark when the flow began; the
        # coordinator observer keeps them dark until it releases.
        flow.start_running()

        self._batch_cancel = CancelToken()
        dialog = TaskProgressDialog(
            self.window,
            "Removing apps",
            cancel_token=self._batch_cancel,
            flow=flow,
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status("Preparing removal…")

        apt_plan = apt_preview.get("plan") if apt_preview else None
        action = getattr(apt_plan, "action", None)
        if action in ("batch-remove", "batch-purge"):
            # The preview runs before the confirm dialog exists, so the
            # plan is built for a plain remove while the purge checkbox
            # only exists at consent. Re-bind the plan to the operation
            # the user just confirmed — the same consent-time mutation as
            # Plan.allow_over_cap: the hash is recomputed, and remove and
            # purge simulate the identical package set, so the confirmed
            # list does not change.
            wanted = "batch-purge" if purge else "batch-remove"
            if action != wanted:
                apt_plan.action = wanted
                apt_plan.plan_hash = apt_plan.compute_hash()
        # The dialog is captured in the closure (G-07): the worker never
        # reads a shared attribute that a later flow could have replaced.
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        run_async(
            lambda: self.batch_worker(flow, dialog, removable, purge, apt_plan),
            on_error=lambda error: self.window._worker_failed("removal", error),
            name="batch-removal",
        )

    def batch_worker(self, flow, dialog, apps, purge=False, apt_plan=None):
        def progress_callback(current, total, message):
            if dialog is not None:
                line = f"[{current}/{total}] {message}"
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )
                GLib.idle_add(
                    dialog.set_status,
                    message,
                )

        def output_callback(line):
            # The privileged transaction is a single report() step, so the
            # streamed run is the only live feed during it: mirror it into
            # the status label (the always-visible surface) and queue the
            # full line for the Details pane, which expands when the dialog
            # finishes. Curated result messages are untouched — ASYNC-1
            # governs those, not the live output every other flow shows.
            if dialog is None or not str(line or "").strip():
                return
            text = str(line)
            GLib.idle_add(dialog.append_output, text)
            GLib.idle_add(dialog.set_status, text.strip()[:100])

        results, summary = execute_batch_removal(
            apps,
            progress_callback=progress_callback,
            output_callback=output_callback,
            purge=purge,
            apt_plan=apt_plan,
            cancel=self._batch_cancel.event,
        )

        # N-3: the auto-clean pass (Settings toggle) scans the disk for
        # every successfully removed package — a huge leftover tree used
        # to run inside on_batch_finished and pause the UI. The policy
        # runs here on the worker thread; the completion handler only
        # formats the lines this returns.
        auto_clean_lines = []
        if any(success for _app, success, _message in results):
            for app, success, _message in results:
                if not success:
                    continue
                cleaned = app_leftovers.auto_clean_after(
                    getattr(app, "manager", ""),
                    getattr(app, "package_id", ""),
                )
                if cleaned is None:
                    continue
                folders, files, size, notes = cleaned
                auto_clean_lines.append(
                    f"Leftovers removed: {folders} folder(s), "
                    f"{files} file(s), {size} bytes"
                )
                auto_clean_lines.extend(f"  {note}" for note in notes)

        # N-8: one saved report per batch — what was removed, what the
        # keep list protected, what residual configuration was left.
        # Gathered and written here (worker thread: registry checks and
        # dpkg queries are subprocesses), so the main loop only ever
        # receives a path, and a report that cannot be written must not
        # fail a removal that already happened.
        report_path = None
        try:
            keep = tuple(settings.current()["cleanup_keep_paths"])
            report_path = post_removal_report.save_for_batch(
                results, keep=keep
            )
        except Exception as error:
            _log_action(
                f"REMOVAL_REPORT_FAILED "
                f"error={type(error).__name__}: {error}"
            )

        GLib.idle_add(
            self.on_batch_finished,
            flow,
            dialog,
            results,
            summary,
            auto_clean_lines,
            report_path,
        )

    def on_batch_finished(
        self,
        flow,
        dialog,
        results,
        summary,
        auto_clean_lines=None,
        report_path=None,
    ):
        for app, success, _message in results:
            if success:
                self.window.marked_keys.discard(app_key(app))

        self.window.save_marked_keys()

        success_count = sum(1 for _, success, _ in results if success)
        failed_count = len(results) - success_count

        lines = []

        for app, success, message in results[:30]:
            status = "OK" if success else "FAIL"
            name = getattr(app, "name", "Unknown")
            first_line = (message or "").splitlines()[0] if message else ""

            lines.append(f"[{status}] {name}: {first_line}")

        if len(results) > 30:
            lines.append(f"…and {len(results) - 30} more")

        detailed = "\n".join(lines)

        if dialog is not None and detailed:
            dialog.append_output("")
            dialog.append_output(detailed)

        # Auto-clean outcomes were computed off-thread in batch_worker
        # (N-3); this loop only reports them into the open dialog.
        if auto_clean_lines and dialog is not None:
            for line in auto_clean_lines:
                dialog.append_output(line)

        # N-8: point at the saved report. The dialog is only still open
        # for a partial/failed run (a full success closes it below), so
        # the success path repeats the path in its message instead.
        if report_path is not None and dialog is not None:
            dialog.append_output("")
            dialog.append_output(f"Post-removal report: {report_path}")

        stopped = self._batch_cancel.cancelled and any(
            (message or "").startswith((CANCELLED_MESSAGE, NOT_STARTED_MESSAGE))
            for _app, _success, message in results
        )
        if stopped and dialog is not None:
            # Some items may have completed or failed before the stop took
            # effect; the dialog says "Stopped", and the summary lists each
            # state separately rather than calling a partial run cancelled.
            self.window._finish_flow(flow, "cancelled", completed=success_count)
            # The refresh runs only once the flow is terminal: a live
            # flow's reload is deferred until the gate opens (CONCUR-1).
            self.window.reload()
            dialog.finish_cancelled(
                summary, partial=success_count > 0
            )
            # The dialog stays open for review; the gate releases when the
            # user closes it (the connect("closed") set up above).
            return False

        if failed_count == 0:
            self.window._finish_flow(flow, "ok")
            self.window.reload()
            self.window._close_flow_dialog(
                dialog,
                "ok",
                summary or "Removal completed successfully.",
                flow=flow,
            )

            body = summary if summary else "Removal completed successfully."
            if report_path is not None:
                body += f"\n\nPost-removal report:\n{report_path}"
            self.window.show_message(
                "Removal finished",
                body,
                Gtk.MessageType.INFO,
            )
        else:
            self.window._finish_flow(flow, "failed")
            self.window.reload()
            if dialog is not None:
                dialog.finish_failure(summary)
                # Kept open for review; release happens on close.

        return False
