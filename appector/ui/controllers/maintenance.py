"""Maintenance workflows extracted from window.py (A-01): the leftover
purge, APT autoremove and Flatpak unused-runtimes cleanup.

The window used to spread these workflows over sixteen methods across
distant regions of a 6,000-line file: preview scan -> selection ->
simulation plan (consent) -> execution. They live here now — one
controller per workflow family (R2 of the Phase 5 plan) — and reach the
window only through ``self.window`` for the shared services: the flow
gate, dialog hosting, confirm dialogs, marked keys, reload.

Preview workers report failures through ``describe_exit`` (ASYNC-1): the
dialog shows the mapped sentence, never raw command output.
"""

import shutil

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import GLib, Gtk

from ..._proc import _log_action
from ...actions import (
    app_key,
    execute_apt_autoremove,
    get_apt_autoremove_preview,
    get_removal_size_estimate,
)
from ...flow import FlowState
from ...managers.flatpak import (
    execute_flatpak_unused_cleanup,
    get_flatpak_unused_preview,
)
from ...policy import is_critical_apt_package_name
from ...residual import (
    RESIDUAL_PURGE_BACKUP_KEEP,
    backup_root_dir,
    get_purge_backup_summaries,
    get_residual_conffile_details,
    list_purge_backups,
    prune_old_purge_backups,
    purge_leftover_configs,
    simulate_leftover_purge,
)
from ...result import describe_exit
from ...scanners import scan_leftover_configs
from ..confirm_dialog import ConfirmPlanDialog
from ..progress_dialog import TaskProgressDialog
from ..tasks import CancelToken, run_async


class MaintenanceController:
    """The maintenance workflows, owned end to end."""

    def __init__(self, window):
        self.window = window
        # Keys marked before a purge; dropped from the marks when the
        # purge finishes so the marks follow what is still installed.
        self._pending_leftover_keys = []
        # The autoremove's cancel token: a fresh one is created each time
        # the user accepts the preview.
        self._autoremove_cancel = None

    # ------------------------------------------------------------
    # APT residual configuration cleanup
    # ------------------------------------------------------------

    def on_leftover_cleanup_clicked(self, button=None):
        flow = self.window.begin_flow("leftover check")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window,
            "Checking leftover APT configurations",
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Checking for removed packages with remaining configuration files…"
        )
        run_async(
            lambda: self.leftover_cleanup_preview_worker(flow, dialog),
            on_error=lambda error: self.window._worker_failed(
                "leftover configuration check", error
            ),
            name="leftover-preview",
        )

    def leftover_cleanup_preview_worker(self, flow, dialog):
        size_estimate = ""
        conffile_details = {}
        try:
            leftovers = scan_leftover_configs()
        except OSError as error:
            # ASYNC-1: the scanners raise OSError carrying the command's
            # stderr (or their own curated fallback). The dialog gets the
            # mapped sentence — never raw output.
            success, leftovers = False, []
            message = describe_exit(
                None, str(error), "Leftover configuration check"
            )
        except Exception as error:
            success, leftovers, message = False, [], str(error)
        else:
            success, message = True, ""
            # G-01: both of these run subprocesses. They used to run on the
            # GTK thread when the scan finished; keep them in this worker.
            package_ids = [
                app.package_id for app in leftovers if app.package_id
            ]
            try:
                conffile_details = get_residual_conffile_details(package_ids[:100])
            except Exception:
                conffile_details = {}
            try:
                size_estimate = get_removal_size_estimate(leftovers)
            except Exception as error:
                size_estimate = (
                    f"Estimated space to be freed: unavailable ({error})"
                )

        GLib.idle_add(
            self.on_leftover_cleanup_preview_finished,
            flow,
            dialog,
            success,
            leftovers,
            message,
            size_estimate,
            conffile_details,
        )

    def on_leftover_cleanup_preview_finished(
        self, flow, dialog, success, leftovers, error, size_estimate="",
        conffile_details=None
    ):
        self.window._finish_flow(flow, "ok" if success else "failed")
        self.window._close_flow_dialog(
            dialog, "ok" if success else "failed", flow=flow
        )
        self.window._release_flow(flow)

        if not success:
            self.window.show_message(
                "Leftover configuration check failed",
                error or "Could not check residual APT configurations.",
                Gtk.MessageType.ERROR,
            )
            return False

        if not leftovers:
            self.window.show_message(
                "No leftover APT configurations",
                "No removed APT packages with remaining configuration files were found.",
                Gtk.MessageType.INFO,
            )
            return False

        package_ids = [app.package_id for app in leftovers if app.package_id]
        conffile_details = conffile_details or {}
        total_conffiles = sum(
            len(conffile_details.get(app.package_id) or [])
            for app in leftovers
        )
        critical = [
            app.package_id
            for app in leftovers
            if is_critical_apt_package_name(app.package_id)
        ]
        try:
            existing_backups = len(list_purge_backups())
        except Exception:
            existing_backups = 0

        lines = [
            "These packages are already removed. Only their configuration "
            "files remain. Purging does not uninstall any installed package.",
            "",
            "This is different from orphaned packages (installed APT "
            "dependencies) and unused Flatpak runtimes.",
            "",
            f"Residual configurations detected: {len(package_ids)} package(s), "
            f"{total_conffiles} dpkg-registered conffile(s)",
            f"Existing purge backups: {existing_backups}",
            "",
            size_estimate,
            "",
        ]

        if critical:
            lines.extend([
                "System packages among residuals — purging deletes their saved "
                "customizations (a backup is still made):",
                "",
                *[f"• {name}" for name in critical[:10]],
                "",
            ])

        lines.extend([
            "Configurations available to purge:",
            "",
            *[f"• {package_id}" for package_id in package_ids[:30]],
        ])
        if len(package_ids) > 30:
            lines.append(f"• …and {len(package_ids) - 30} more")

        # With more than one candidate, let the user narrow the selection first so
        # a single purge never removes residuals the user did not intend.
        if len(leftovers) > 1:
            dialog, holder = self.show_leftover_purge_select(
                leftovers, conffile_details
            )

            def on_selection(apps):
                if not apps:
                    self.window.show_toast("Purge cancelled")
                    return
                self._confirm_leftover_purge(apps, conffile_details)

            holder["callback"] = on_selection
            # G-03: the selector always returns (dialog, holder); a None
            # dialog means there was nothing to choose and the callback
            # should run directly instead of unpacking a list by mistake.
            if dialog is not None:
                dialog.present()
            else:
                on_selection(holder["apps"])
            return False

        self._confirm_leftover_purge(leftovers, conffile_details)
        return False

    def _confirm_leftover_purge(self, leftovers, conffile_details=None):
        """U1/U2: residual-purge confirmation on the plan dialog.

        The APT simulation and the size estimate run in a worker behind a
        progress dialog (they used to block the GTK thread); the plan
        dialog then shows the full package list, the conffile count, and
        the simulation output — with Purge disabled until everything
        loaded, and not offered at all when the simulation is blocked.
        """
        conffile_details = conffile_details or {}
        package_ids = [
            app.package_id for app in leftovers if getattr(app, "package_id", "")
        ]
        if not package_ids:
            return

        # One flow spans simulation, consent and execution (CONCUR-1).
        flow = self.window.begin_flow("residual purge")
        if flow is None:
            return

        def work():
            try:
                sim_success, sim_output, sim_purged = simulate_leftover_purge(
                    package_ids
                )
            except Exception as error:
                sim_success, sim_output, sim_purged = False, str(error), []
            try:
                estimate = get_removal_size_estimate(leftovers)
            except Exception as error:
                estimate = f"Estimated space to be freed: unavailable ({error})"
            return sim_success, sim_output, sim_purged, estimate

        progress = TaskProgressDialog(
            self.window, "Simulating the purge"
        )
        self.window.coordinator.attach_dialog(progress)
        progress.present(self.window)
        progress.set_status(
            "Simulating the APT purge (no changes are made)…"
        )

        def on_ready(result):
            # The simulation dialog is done; the plan dialog takes over
            # the flow, so the gate stays closed (release=False).
            self.window._close_flow_dialog(progress, "ok", release=False)
            sim_success, sim_output, _sim_purged, estimate = result
            self._show_leftover_purge_plan(
                leftovers, package_ids, conffile_details,
                sim_success, sim_output, estimate,
                flow=flow,
            )

        run_async(
            work,
            on_done=on_ready,
            on_error=lambda error: self.window._worker_failed(
                "purge simulation", error
            ),
            name="leftover-simulation",
        )

    def _show_leftover_purge_plan(
        self, leftovers, package_ids, conffile_details,
        sim_success, sim_output, estimate, flow=None,
    ):
        """Present the residual-purge plan (U1)."""
        total_conffiles = sum(
            len(conffile_details.get(package_id) or [])
            for package_id in package_ids
        )
        critical = [p for p in package_ids if is_critical_apt_package_name(p)]

        try:
            existing_backups = len(list_purge_backups())
        except Exception:
            existing_backups = 0

        warnings = []
        if critical:
            warnings.append(
                "System packages selected — their saved customizations will "
                "be deleted (a backup is still made): "
                + ", ".join(critical[:15])
            )

        notes = [
            "These packages are already removed; only their configuration "
            "files remain.",
            "Appector backs up dpkg-registered conffiles (as root) before "
            "purging, and aborts if any file cannot be backed up safely. "
            f"Only the newest {RESIDUAL_PURGE_BACKUP_KEEP} backups are kept. "
            "This is a recovery copy, "
            "not an automatic restore.",
            "Maintainer purge scripts may remove files beyond the conffiles "
            "listed; review the simulation output.",
            f"Existing purge backups: {existing_backups}",
        ]

        files_to_delete = []
        for package_id in package_ids:
            files_to_delete.extend(conffile_details.get(package_id) or [])

        # The simulation is the authoritative preview — show its output as
        # part of the plan (selectable, scrollable, never a hidden surprise).
        simulation_text = (sim_output or "").strip()
        if simulation_text:
            shown = simulation_text[:1200]
            if len(simulation_text) > 1200:
                shown += "\n…(truncated; the full output is in the activity log)"
            notes.append("APT purge simulation (no changes made):\n" + shown)

        # CONCUR-1: consent bookkeeping for the flow that waited through
        # the simulation. Defined before the dialog so both closures share
        # one flag.
        confirmed = {"accepted": False}

        def on_confirm_purge():
            confirmed["accepted"] = True
            self.start_purge_leftovers(leftovers, flow=flow)

        def check_purge_consent(*_args):
            if confirmed["accepted"]:
                return False
            # Declined (Escape, Cancel, or a click away): nothing ran.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)
            return False

        dialog = ConfirmPlanDialog(
            self.window,
            f"Purge {len(package_ids)} leftover APT configuration(s)?",
            heading=(
                f"{len(package_ids)} package(s), {total_conffiles} "
                "dpkg-registered conffile(s). The simulation below shows "
                "exactly what apt would do; no changes have been made."
            ),
            selected=package_ids,
            files_to_delete=files_to_delete or None,
            warnings=warnings or None,
            notes=notes,
            confirm_label="Purge",
            destructive=True,
            on_confirm=on_confirm_purge,
        )
        dialog.set_disk_estimate(estimate)

        if flow is not None:
            # CONCUR-1: the plan waits for consent; dismissing it ends the
            # flow. ``ConfirmPlanDialog`` closes itself *before* running
            # the accept handler, so the verdict is read one idle turn
            # later, when both paths have had their say.
            flow.ask_confirmation()
            dialog.connect(
                "closed",
                lambda *_args: GLib.idle_add(check_purge_consent),
            )

        if not sim_success:
            # Purging is blocked: the dialog explains why without offering
            # a Purge button, and the reason is recorded.
            dialog.set_blocked(
                "The APT simulation failed; purging is blocked."
            )
            _log_action(
                "LEFTOVER_PURGE_SIMULATION_BLOCKED "
                f"output={simulation_text[:400]}"
            )

        dialog.present(self.window)

    def show_leftover_purge_select(self, leftovers, conffile_details=None):
        """Show a selection dialog for residual packages before purging.

        GTK dialogs are event-driven, so this returns the dialog plus a holder
        dict. The holder's "apps" key is updated to the still-checked
        `AppEntry` objects when the dialog closes (empty list if cancelled),
        and its "callback" is invoked with that list. Nothing is purged here;
        the caller runs its own confirmation and purge.
        """
        entries = [
            app for app in leftovers if getattr(app, "package_id", "")
        ]
        if len(entries) <= 1:
            # G-03: keep the (dialog, holder) contract for every path so a
            # caller can never unpack the entry list as a dialog.
            return None, {"apps": entries, "callback": None}

        conffile_details = conffile_details or {}

        dialog = Gtk.Dialog(
            transient_for=self.window,
            modal=True,
            title="Select residual configurations to purge",
            default_width=580,
            default_height=520,
        )
        dialog.set_resizable(True)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Continue", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        content = dialog.get_content_area()
        content.set_spacing(8)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(12)
        content.set_margin_end(12)

        hint = Gtk.Label(
            label=(
                "Uncheck anything you want to keep. Only checked packages will "
                "be backed up and purged. You will see a final preview next."
            )
        )
        hint.set_xalign(0)
        hint.set_wrap(True)
        hint.add_css_class("dim-label")
        content.append(hint)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        list_box.set_margin_top(8)
        checks = []

        for app in entries:
            files = conffile_details.get(app.package_id) or []
            suffix = f" — {len(files)} conffile(s)" if files else ""
            critical = is_critical_apt_package_name(app.package_id)

            row = Gtk.CheckButton()
            row.set_active(True)
            label = Gtk.Label(
                label=f"{app.package_id}{suffix}"
                + ("  (system package)" if critical else "")
            )
            label.set_xalign(0)
            label.set_wrap(True)
            label.set_selectable(True)
            row.set_child(label)
            list_box.append(row)
            checks.append((row, app))

        scrolled.set_child(list_box)
        content.append(scrolled)

        def on_response(current_dialog, response, holder):
            current_dialog.destroy()
            holder["apps"] = (
                [app for row, app in checks if row.get_active()]
                if response == Gtk.ResponseType.OK
                else []
            )
            if holder.get("callback"):
                holder["callback"](holder["apps"])

        holder = {"apps": entries, "callback": None}
        dialog.connect("response", on_response, holder)
        return dialog, holder

    # ------------------------------------------------------------
    # Leftover purge execution
    # ------------------------------------------------------------

    def start_purge_leftovers(self, leftovers, flow=None):
        if flow is None:
            # A fresh flow: the plan dialog was the consent step.
            flow = self.window.begin_flow("residual purge")
            if flow is None:
                return
            flow.ask_confirmation()
        if not flow.terminal and flow.state is FlowState.AWAITING_CONFIRMATION:
            flow.start_running()

        self._pending_leftover_keys = [app_key(app) for app in leftovers]

        package_ids = [
            getattr(app, "package_id", "")
            for app in leftovers
            if getattr(app, "package_id", "")
        ]

        dialog = TaskProgressDialog(
            self.window,
            "Purging leftovers",
            flow=flow,
        )
        self.window.coordinator.attach_dialog(dialog)
        # The results summary stays on screen for review: the gate
        # releases when the user closes the dialog.
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(
            "Purging leftover configuration packages…"
        )

        run_async(
            lambda: self.purge_leftover_worker(flow, dialog, package_ids),
            on_error=lambda error: self.window._worker_failed(
                "leftover purge", error
            ),
            name="purge-leftovers",
        )

    def purge_leftover_worker(self, flow, dialog, package_ids):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        success, message = purge_leftover_configs(
            package_ids,
            output_callback=output_callback,
        )

        GLib.idle_add(
            self.on_purge_leftovers_finished,
            flow,
            dialog,
            success,
            message,
        )

    def on_purge_leftovers_finished(self, flow, dialog, success, message):
        self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:

            if success:
                dialog.finish_results(message)

                for key in getattr(self, "_pending_leftover_keys", []):
                    self.window.marked_keys.discard(key)

                self.window.save_marked_keys()
                self._pending_leftover_keys = []

                self.window.reload()
            else:
                dialog.finish_failure(message)
            # Either way the dialog stays open for review; the "closed"
            # handler releases the gate.
        else:
            self.window._release_flow(flow)

        return False

    # ------------------------------------------------------------
    # Autoremove and Flatpak runtime cleanup
    # ------------------------------------------------------------

    def on_autoremove_clicked(self, button=None):
        if not shutil.which("apt-get"):
            self.window.show_message(
                "APT not available",
                "The apt-get command was not found on this system.",
                Gtk.MessageType.WARNING,
            )
            return

        # Show progress while checking preview
        flow = self.window.begin_flow("autoremove check")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window, "Checking orphaned packages"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status("Checking for orphaned packages…")

        run_async(
            lambda: self.autoremove_preview_worker(flow, dialog),
            on_error=lambda error: self.window._worker_failed(
                "autoremove check", error
            ),
            name="autoremove-preview",
        )

    def autoremove_preview_worker(self, flow, dialog):
        success, packages, space_freed, raw_output, plan = get_apt_autoremove_preview()

        GLib.idle_add(
            self.on_autoremove_preview_finished,
            flow,
            dialog,
            success,
            packages,
            space_freed,
            raw_output,
            plan,
        )

    def on_autoremove_preview_finished(
        self, flow, dialog, success, packages, space_freed, raw_output, plan=None
    ):
        if not success:
            self.window._finish_flow(flow, "failed")
            self.window._close_flow_dialog(dialog, "failed", flow=flow)
            self.window.show_message(
                "Autoremove check failed",
                describe_exit(None, raw_output, "Autoremove check"),
                Gtk.MessageType.ERROR,
            )
            return False

        # The preview's dialog is done, but the flow it belongs to waits
        # for consent: the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if not packages:
            self.window.show_message(
                "No orphaned packages",
                "No orphaned APT dependencies were found.\n\n"
                "Your system is already clean.",
                Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        # Build confirmation dialog
        lines = []
        lines.append("The following orphaned packages will be removed:")
        lines.append("")

        for pkg in packages[:30]:
            lines.append(f"• {pkg}")

        if len(packages) > 30:
            lines.append(f"• …and {len(packages) - 30} more")

        if space_freed:
            lines.append("")
            lines.append(space_freed)

        message = "\n".join(lines)

        title = f"Remove {len(packages)} orphaned packages?"

        def do_autoremove():
            flow.start_running()
            self._autoremove_cancel = CancelToken()
            dialog = TaskProgressDialog(
                self.window,
                "Removing orphaned packages",
                cancel_token=self._autoremove_cancel,
                flow=flow,
            )
            self.window.coordinator.attach_dialog(dialog)
            dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
            dialog.present(self.window)
            dialog.set_status("Removing orphaned packages…")
            run_async(
                lambda: self.autoremove_worker(flow, dialog, plan),
                on_error=lambda error: self.window._worker_failed(
                    "autoremove", error
                ),
                name="autoremove",
            )

        def do_decline():
            # Nothing has mutated the system: the flow ends right here.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)

        flow.ask_confirmation()
        self.window._show_confirm_dialog(
            title, message, "Remove", do_autoremove, on_decline=do_decline
        )
        return False

    def autoremove_worker(self, flow, dialog, plan=None):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        cancel = getattr(self.window, "_autoremove_cancel", None)
        success, message = execute_apt_autoremove(
            output_callback=output_callback,
            plan=plan,
            cancel=cancel.event if cancel is not None else None,
        )

        GLib.idle_add(
            self.on_autoremove_finished,
            flow,
            dialog,
            success,
            message,
            bool(cancel is not None and cancel.cancelled and not success),
        )

    def on_autoremove_finished(self, flow, dialog, success, message, cancelled=False):
        if cancelled:
            self.window._finish_flow(flow, "cancelled")
        else:
            self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:

            if cancelled:
                dialog.finish_cancelled(message)
                self.window.reload()
                # Kept open for review; the "closed" handler releases the
                # gate.
            elif success:
                self.window._close_flow_dialog(dialog, "ok", flow=flow)
                self.window.reload()
                self.window.show_message(
                    "Cleanup finished",
                    "Orphaned packages were removed successfully.",
                    Gtk.MessageType.INFO,
                )
            else:
                dialog.finish_failure(message)
                # Kept open for review; the "closed" handler releases the
                # gate.
        else:
            self.window._release_flow(flow)

        return False

    # ------------------------------------------------------------
    # Flatpak Unused Runtimes Cleanup
    # ------------------------------------------------------------

    def on_flatpak_cleanup_clicked(self, button=None):
        if not shutil.which("flatpak"):
            self.window.show_message(
                "Flatpak not available",
                "The flatpak command was not found on this system.",
                Gtk.MessageType.WARNING,
            )
            return

        # Show progress while checking
        flow = self.window.begin_flow("Flatpak runtime check")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window, "Checking Flatpak runtimes"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Checking for unused Flatpak runtimes…"
        )

        run_async(
            lambda: self.flatpak_cleanup_preview_worker(flow, dialog),
            on_error=lambda error: self.window._worker_failed(
                "Flatpak runtime check", error
            ),
            name="flatpak-cleanup-preview",
        )

    def flatpak_cleanup_preview_worker(self, flow, dialog):
        success, preview_text, raw_output = get_flatpak_unused_preview()

        GLib.idle_add(
            self.on_flatpak_cleanup_preview_finished,
            flow,
            dialog,
            success,
            preview_text,
            raw_output,
        )

    def on_flatpak_cleanup_preview_finished(
        self, flow, dialog, success, preview_text, raw_output
    ):
        if not success:
            self.window._finish_flow(flow, "failed")
            self.window._close_flow_dialog(dialog, "failed", flow=flow)
            self.window.show_message(
                "Flatpak check failed",
                describe_exit(None, raw_output, "Flatpak check"),
                Gtk.MessageType.ERROR,
            )
            return False

        # The preview's dialog is done, but the flow it belongs to waits
        # for consent: the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if not preview_text:
            self.window.show_message(
                "No unused runtimes",
                "No unused Flatpak runtimes were found.",
                Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        message = "Flatpak identified these unused runtimes for removal:\n\n" + preview_text

        title = "Remove unused Flatpak runtimes?"

        def do_cleanup():
            flow.start_running()
            dialog = TaskProgressDialog(
                self.window, "Cleaning Flatpak runtimes"
            )
            self.window.coordinator.attach_dialog(dialog)
            dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
            dialog.present(self.window)
            dialog.set_status(
                "Removing unused Flatpak runtimes…"
            )
            run_async(
                lambda: self.flatpak_cleanup_worker(flow, dialog),
                on_error=lambda error: self.window._worker_failed(
                    "Flatpak cleanup", error
                ),
                name="flatpak-cleanup",
            )

        def do_decline():
            # Nothing has mutated the system: the flow ends right here.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)

        flow.ask_confirmation()
        self.window._show_confirm_dialog(
            title, message, "Clean Up", do_cleanup, on_decline=do_decline
        )
        return False

    def flatpak_cleanup_worker(self, flow, dialog):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        success, message = execute_flatpak_unused_cleanup(
            output_callback=output_callback,
        )

        GLib.idle_add(
            self.on_flatpak_cleanup_finished,
            flow,
            dialog,
            success,
            message,
        )

    def on_flatpak_cleanup_finished(self, flow, dialog, success, message):
        self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:

            if success:
                self.window._close_flow_dialog(dialog, "ok", flow=flow)
                self.window.reload()
                self.window.show_message(
                    "Cleanup finished",
                    "Unused Flatpak runtimes were removed successfully.",
                    Gtk.MessageType.INFO,
                )
            else:
                dialog.finish_failure(message)
                # Kept open for review; the "closed" handler releases the
                # gate.
        else:
            self.window._release_flow(flow)

        return False

    def on_cleanup_residuals_clicked(self, button=None):
        dialog = Gtk.Dialog(
            transient_for=self.window,
            modal=True,
            title="Cleanup & residuals",
            default_width=600,
        )
        dialog.set_resizable(True)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.connect(
            "response",
            lambda current_dialog, _response: current_dialog.destroy(),
        )

        content = dialog.get_content_area()
        content.set_spacing(12)
        content.set_margin_top(16)
        content.set_margin_bottom(16)
        content.set_margin_start(16)
        content.set_margin_end(16)

        warning = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
        )
        warning.add_css_class("card")
        warning.set_margin_bottom(4)
        warning_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        warning_icon.set_valign(Gtk.Align.START)
        warning_text = Gtk.Label(
            label=(
                "These cleanup tools are experimental and may remove packages, "
                "runtimes, or configuration files. Apart from limited copies of "
                "dpkg-registered APT conffiles, Appector does not yet provide a "
                "complete backup or one-click restore system. Purge backups keep "
                f"only the newest {RESIDUAL_PURGE_BACKUP_KEEP} copies and cover "
                "conffiles only. Review every "
                "preview carefully; proceed only if you understand the changes. "
                "You are responsible for confirming each cleanup."
            )
        )
        warning_text.set_wrap(True)
        warning_text.set_xalign(0)
        warning.append(warning_icon)
        warning.append(warning_text)
        content.append(warning)

        try:
            backup_count = len(list_purge_backups())
        except Exception:
            backup_count = 0
        try:
            total_files = sum(
                summary.get("backed_up", 0)
                for summary in get_purge_backup_summaries()
            )
        except Exception:
            total_files = 0

        backup_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        backup_row.set_margin_bottom(4)
        backup_label = Gtk.Label()
        backup_label.set_xalign(0)
        backup_label.add_css_class("dim-label")
        backup_label.set_hexpand(True)
        backup_label.set_wrap(True)

        def backup_summary_text(count, files):
            noun = "purge backup" if count == 1 else "purge backups"
            return (
                f"{count} {noun} kept "
                f"({files} configuration file{'s' if files != 1 else ''} "
                f"copied in total) — newest "
                f"{RESIDUAL_PURGE_BACKUP_KEEP} retained."
            )

        backup_label.set_label(backup_summary_text(backup_count, total_files))
        prune_button = Gtk.Button(label="Prune old backups")
        prune_button.set_tooltip_text(
            f"Keep only the newest {RESIDUAL_PURGE_BACKUP_KEEP} purge backups "
            f"under {backup_root_dir()}. Only backups beyond that limit are "
            "deleted."
        )
        prune_button.set_sensitive(
            backup_count > RESIDUAL_PURGE_BACKUP_KEEP
        )
        browse_button = Gtk.Button(label="Browse…")
        browse_button.set_tooltip_text(
            "Inspect saved pre-purge backups: which packages each purge "
            "covered, and the file paths and SHA-256 hashes recorded for it. "
            "A backup with no files means those packages registered no "
            "dpkg configuration files. Appector does not restore files."
        )

        def on_prune_clicked(_button):
            try:
                removed, kept = prune_old_purge_backups()
                try:
                    files = sum(
                        summary.get("backed_up", 0)
                        for summary in get_purge_backup_summaries()
                    )
                except Exception:
                    files = 0
                backup_label.set_label(backup_summary_text(kept, files))
                prune_button.set_sensitive(kept > 10)
                self.window.show_toast(
                    f"Pruned {removed} old backup(s); {kept} retained."
                    if removed
                    else (
                        "Nothing to prune: only the newest "
                        f"{RESIDUAL_PURGE_BACKUP_KEEP} backups are kept, and "
                        f"you have {kept}."
                    )
                )
            except Exception as error:
                self.window.show_message(
                    "Prune failed", str(error), Gtk.MessageType.ERROR
                )

        prune_button.connect("clicked", on_prune_clicked)
        browse_button.connect(
            "clicked",
            lambda _button: self.on_show_purge_backups_clicked(dialog),
        )
        backup_row.append(backup_label)
        backup_row.append(browse_button)
        backup_row.append(prune_button)
        content.append(backup_row)

        actions = (
            (
                "Remove unused APT dependencies…",
                "Preview auto-removable packages and estimated disk space.",
                self.window.maintenance.on_autoremove_clicked,
            ),
            (
                "Purge leftover APT configurations…",
                "Simulate the purge, review conffiles and backup, then purge.",
                self.window.maintenance.on_leftover_cleanup_clicked,
            ),
            (
                "Remove unused Flatpak runtimes…",
                "Review runtimes Flatpak reports as no longer needed.",
                self.window.maintenance.on_flatpak_cleanup_clicked,
            ),
        )
        for title, description, callback in actions:
            action_button = Gtk.Button()
            action_button.add_css_class("flat")
            action_button.set_hexpand(True)
            row = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL,
                spacing=4,
            )
            row.set_margin_top(8)
            row.set_margin_bottom(8)
            row.set_margin_start(8)
            row.set_margin_end(8)

            heading = Gtk.Label(label=title)
            heading.set_xalign(0)
            heading.add_css_class("heading")
            detail = Gtk.Label(label=description)
            detail.set_xalign(0)
            detail.set_wrap(True)
            detail.add_css_class("dim-label")
            row.append(heading)
            row.append(detail)

            action_button.set_child(row)

            def choose_action(_button, action_callback=callback):
                dialog.destroy()
                action_callback()

            action_button.connect("clicked", choose_action)
            content.append(action_button)

        dialog.present()
        return False

    def on_show_purge_backups_clicked(self, parent=None):
        """Browse retained pre-purge backups (read-only inspection)."""
        dialog = Gtk.Dialog(
            transient_for=parent or self.window,
            modal=True,
            title="Pre-purge backups",
            default_width=760,
            default_height=560,
        )
        dialog.set_resizable(True)
        dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.connect("response", lambda d, _r: d.destroy())

        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_margin_top(14)
        content.set_margin_bottom(14)
        content.set_margin_start(14)
        content.set_margin_end(14)

        note = Gtk.Label(
            label=(
                "Read-only view of backups Appector made before purging residual "
                "APT configuration. Appector does not restore files for you. To "
                "restore one manually, check the manifest record, confirm the "
                "target path is correct, and copy the saved file back with the "
                "recorded ownership and mode."
            )
        )
        note.set_wrap(True)
        note.set_xalign(0)
        note.add_css_class("dim-label")
        content.append(note)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10
        )
        scrolled.set_child(results_box)

        try:
            summaries = get_purge_backup_summaries()
        except Exception as error:
            summaries = []
            results_box.append(
                Gtk.Label(label=f"Could not read backups: {error}")
            )

        if not summaries:
            empty = Gtk.Label(
                label=(
                    "No pre-purge backups have been created yet.\n\n"
                    "A backup is written each time Appector purges residual "
                    "APT configuration. Purges that have nothing to copy still "
                    "record a manifest, which is why a backup can list no "
                    "files."
                )
            )
            empty.set_xalign(0)
            empty.set_wrap(True)
            empty.add_css_class("dim-label")
            results_box.append(empty)
        else:
            for summary in summaries:
                results_box.append(
                    self._build_purge_backup_expander(summary)
                )

        content.append(scrolled)
        dialog.present()
        return False

    def _build_purge_backup_expander(self, summary):
        status = summary.get("status", "unknown")
        packages = summary.get("packages") or []
        backed_up = summary.get("backed_up", 0)
        if backed_up:
            file_phrase = (
                f"{backed_up} configuration file"
                f"{'s' if backed_up != 1 else ''} copied"
            )
        else:
            file_phrase = "no config files registered"
        heading_text = (
            f"{summary.get('name', '')} — {status}, "
            f"{len(packages)} package"
            f"{'s' if len(packages) != 1 else ''}, {file_phrase}"
        )
        expander = Gtk.Expander(label=heading_text)
        expander.add_css_class("card")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(8)
        box.set_margin_end(8)

        created = Gtk.Label(label=f"Created: {summary.get('created_at') or 'unknown'}")
        created.set_xalign(0)
        created.add_css_class("caption")
        created.add_css_class("dim-label")
        box.append(created)

        if summary.get("error"):
            error_label = Gtk.Label(
                label=f"Backup error: {summary['error']}"
            )
            error_label.set_xalign(0)
            error_label.set_wrap(True)
            error_label.add_css_class("error")
            box.append(error_label)

        if summary.get("note"):
            note_label = Gtk.Label(label=summary["note"])
            note_label.set_xalign(0)
            note_label.set_wrap(True)
            note_label.add_css_class("dim-label")
            box.append(note_label)

        file_list = summary.get("files") or []
        if not file_list:
            # An empty manifest is usually good news, not a broken backup:
            # dpkg registered no conffiles for these packages, so there was
            # nothing to copy. Say so, instead of implying a failure.
            explanation = Gtk.Label(
                label=(
                    "No configuration files to back up — dpkg registered no "
                    "conffiles for "
                    + (
                        "this package."
                        if len(summary.get("packages") or []) <= 1
                        else "these packages."
                    )
                    + " Nothing was deleted that Appector had not copied."
                )
            )
            explanation.set_xalign(0)
            explanation.set_wrap(True)
            explanation.add_css_class("dim-label")
            box.append(explanation)
        else:
            for record in file_list[:200]:
                if record.get("status") == "missing":
                    suffix = " (missing at backup time)"
                elif record.get("type") == "symlink":
                    suffix = " (symlink)"
                else:
                    size = record.get("size")
                    suffix = f" ({size} bytes)" if isinstance(size, int) else ""
                line = Gtk.Label(
                    label=f"{record.get('path', '')}{suffix}"
                    f"  — {record.get('package', '')}"
                )
                line.set_xalign(0)
                line.set_wrap(True)
                line.set_selectable(True)
                line.add_css_class("caption")
                box.append(line)
            if len(file_list) > 200:
                box.append(
                    Gtk.Label(
                        label=f"…and {len(file_list) - 200} more recorded files."
                    )
                )

        expander.set_child(box)
        return expander
