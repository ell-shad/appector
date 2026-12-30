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

from gi.repository import Adw, Gdk, GLib, Gtk

from ..._proc import _log_action
from ... import (
    app_leftovers,
    cleanup,
    cleanup_rules,
    settings,
    snap_revisions,
    system_leftovers,
)
from ...actions import (
    app_key,
    execute_apt_autoremove,
    get_apt_autoremove_preview,
    get_removal_size_estimate,
)
from ...flow import FlowState
from ...helper_client import (
    HelperProtocolError,
    HelperUnavailable,
    clean_apt,
    clean_leftovers_system,
    enable_apt_repo,
    list_leftovers_system,
    remove_snap_revisions,
    restore_conffiles,
    undo_last_operation,
)
from ...plans import Plan, over_cap_warning
from ...managers.flatpak import (
    execute_flatpak_unused_cleanup,
    get_flatpak_unused_preview,
)
from ...policy import (
    APT_MAX_REMOVALS,
    APT_SOURCE_URL_RE,
    is_critical_apt_package_name,
)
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
from ..dialogs import confirm_flow
from ..leftover_selection import LeftoverSelection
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
        # The open Clean up chooser, if any: the chooser stays open
        # between cleaners, so a second shortcut press raises it instead
        # of stacking a second chooser. Cleared on "closed".
        self._cleanup_chooser = None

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
            sim_success, sim_output, sim_purged, estimate = result
            self._show_leftover_purge_plan(
                leftovers, package_ids, conffile_details,
                sim_success, sim_output, estimate,
                sim_purged=sim_purged, flow=flow,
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
        sim_success, sim_output, estimate, sim_purged=None, flow=None,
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
        # The helper's gate refuses a purge cascade over APT_MAX_REMOVALS
        # unless the plan carries the one-shot consent; the consent is
        # taken here, where the simulation's own list is on screen.
        over_cap = bool(sim_purged) and len(sim_purged) > APT_MAX_REMOVALS
        if over_cap:
            warnings.append(over_cap_warning(len(sim_purged)))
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
            confirm_label="Purge anyway" if over_cap else "Purge",
            destructive=True,
            on_confirm=None,  # set below
        )
        dialog.set_disk_estimate(estimate)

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

        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self.start_purge_leftovers(
                leftovers, flow=flow, cap_override=over_cap
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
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

    def start_purge_leftovers(self, leftovers, flow=None, cap_override=False):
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
            lambda: self.purge_leftover_worker(
                flow, dialog, package_ids, cap_override=cap_override
            ),
            on_error=lambda error: self.window._worker_failed(
                "leftover purge", error
            ),
            name="purge-leftovers",
        )

    def purge_leftover_worker(
        self, flow, dialog, package_ids, cap_override=False
    ):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        success, message = purge_leftover_configs(
            package_ids,
            output_callback=output_callback,
            cap_override=cap_override,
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

        # Build confirmation dialog. The execution gate refuses a cascade
        # over APT_MAX_REMOVALS unless the plan carries the one-shot
        # consent — so the consent has to happen here, with the count in
        # plain sight and the button named for what it does.
        over_cap = len(packages) > APT_MAX_REMOVALS

        lines = []
        if over_cap:
            lines.append(over_cap_warning(len(packages)))
            lines.append("")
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
            if over_cap and plan is not None:
                plan.allow_over_cap()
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
            title,
            message,
            "Remove anyway" if over_cap else "Remove",
            do_autoremove,
            on_decline=do_decline,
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
    # File cleanup: user trash/temp/caches and APT (roadmap §13.4/§13.5)
    # ------------------------------------------------------------

    def on_package_cleanup_clicked(self, button=None):
        """Offer the built-in cleaners, then preview the chosen one.

        The chooser names rules from the compiled catalogue: the user
        picks a rule id, never a path, and every later step — measure,
        confirm, execute — works from that same rule object. User-scoped
        rules run in-process against this user's files; system rules are
        handed to the privileged helper, which re-measures root-side
        before it deletes anything.

        The chooser stays open after a cleaner finishes, so one pass
        over several options does not reopen it; pressing the shortcut
        again raises the open chooser rather than stacking a second one.
        """
        # U5: accelerators are evaluated in the capture phase, so
        # Ctrl+Shift+C must not open the chooser while the user is
        # editing text (same rule as mark-all/remove-marked).
        if self.window.filtering._focus_is_editable():
            return

        if self._cleanup_chooser is not None:
            # Already open — raise it to the top of the dialog stack.
            # (Adw.Dialog presents into the window's dialog host: an
            # already-stacked dialog is raised, never duplicated.)
            self._cleanup_chooser.present()
            return

        user_rules = cleanup_rules.rules_for_scope(cleanup_rules.SCOPE_USER)
        system_rules = (
            cleanup_rules.rules_for_scope(cleanup_rules.SCOPE_SYSTEM)
            if shutil.which("apt-get")
            else []
        )
        rules = user_rules + system_rules
        if not rules:
            self.window.show_message(
                "APT not available",
                "The apt-get command was not found on this system.",
                Gtk.MessageType.WARNING,
            )
            return

        # A real dialog, not an alert: stacked as alert responses the
        # chooser rendered 300x710 — a narrow tower of buttons with no
        # close control, only Cancel. Adw.Dialog pins a readable width
        # and the header bar supplies libadwaita's own close button
        # (the same chrome contract as SettingsDialog).
        dialog = Adw.Dialog()
        dialog.set_title("Clean up")
        dialog.set_content_width(560)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_back_button(False)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(18)
        content.set_margin_end(18)

        intro = Gtk.Label(
            label="Each option shows what it would remove before "
            "anything is deleted."
        )
        intro.set_wrap(True)
        intro.set_xalign(0.0)
        content.append(intro)

        # N-2: type-ahead over the rows below. Sections are collected
        # so the filter can empty them wholesale — a heading over an
        # invisible list would just be noise.
        search = Gtk.SearchEntry()
        search.set_placeholder_text("Filter options…")
        search.set_hexpand(True)
        content.append(search)

        sections = []  # (heading, list box, [(row, title, subtitle)])

        def apply_filter(entry):
            # "changed" rather than SearchEntry's own "search-changed":
            # that one waits out a delay, which would make the filter
            # (and the tests) lag a keystroke for no benefit at this
            # row count.
            query = entry.get_text().strip().casefold()
            visible_total = 0
            for heading, box, section_rows in sections:
                visible = 0
                for row, row_title, subtitle in section_rows:
                    match = (
                        not query
                        or query in row_title.casefold()
                        or query in subtitle.casefold()
                    )
                    row.set_visible(match)
                    visible += match
                heading.set_visible(visible > 0)
                box.set_visible(visible > 0)
                visible_total += visible
            no_match.set_visible(bool(query) and visible_total == 0)

        search.connect("changed", apply_filter)

        # Escape clears a typed filter first; only an empty filter
        # lets the key through to the dialog, which then closes.
        escape_keys = Gtk.EventControllerKey()

        def on_escape(_controller, keyval, _keycode, _state):
            if keyval != Gdk.KEY_Escape:
                return False
            if search.get_text():
                search.set_text("")
                return True
            return False

        escape_keys.connect("key-pressed", on_escape)
        search.add_controller(escape_keys)
        # Reachable for tests: this PyGObject exposes no
        # widget.get_controllers() getter.
        search.escape_controller = escape_keys

        def add_section(title, rows):
            heading = Gtk.Label(label=title)
            heading.add_css_class("heading")
            heading.set_xalign(0.0)
            heading.set_margin_top(14)
            content.append(heading)
            # An ActionRow is a ListBoxRow: only a Gtk.ListBox may hold
            # it (libadwaita warns loudly about any other parent).
            box = Gtk.ListBox()
            box.add_css_class("boxed-list")
            section_rows = []
            for response_id, row_title, subtitle in rows:
                row = self._cleanup_choice_row(
                    response_id, row_title, subtitle
                )
                box.append(row)
                section_rows.append((row, row_title, subtitle or ""))
            content.append(box)
            sections.append((heading, box, section_rows))

        if user_rules:
            add_section(
                "Your files",
                [
                    (rule.rule_id, rule.title, rule.summary)
                    for rule in user_rules
                ],
            )
        if system_rules:
            add_section(
                "System (administrator)",
                [
                    (rule.rule_id, rule.title, rule.summary)
                    for rule in system_rules
                ],
            )
        add_section(
            "Other",
            [
                (
                    "app-leftovers",
                    "App leftovers",
                    "Folders left by uninstalled apps",
                ),
                (
                    "system-leftovers",
                    "System leftovers",
                    "Folders left by uninstalled apps outside your home "
                    "(administrator)",
                ),
                (
                    "cleanup-residuals",
                    "Residual configurations",
                    "APT leftover config files",
                ),
            ],
        )

        no_match = Gtk.Label(label="No options match your filter.")
        no_match.add_css_class("dim-label")
        no_match.set_xalign(0.0)
        no_match.set_margin_top(14)
        no_match.set_visible(False)
        content.append(no_match)

        cancel = Gtk.Button(label="Cancel")
        cancel.set_halign(Gtk.Align.END)
        cancel.set_margin_top(16)
        cancel.connect("clicked", lambda *_args: dialog.close())
        content.append(cancel)

        toolbar.set_content(content)
        dialog.set_child(toolbar)
        # The safe answer owns the initial focus: a reflexive Enter must
        # not start a cleaner. ``map`` runs after libadwaita's own
        # initial-focus pass, so the Cancel button wins.
        dialog.connect("map", lambda *_args: cancel.grab_focus())
        # Captured before presenting so a close during the transition
        # still clears the reference; the identity check keeps a late
        # "closed" from an older chooser from dropping the current one.
        self._cleanup_chooser = dialog
        dialog.connect("closed", self._on_cleanup_chooser_closed)
        dialog.present(self.window)

    def _on_cleanup_chooser_closed(self, dialog, *_args):
        if self._cleanup_chooser is dialog:
            self._cleanup_chooser = None

    def _cleanup_choice_row(self, response_id, title, subtitle):
        """One choice in the Clean up chooser: an activatable row.

        The catalogue id rides on the widget name so the dispatch and
        the tests point at the same identifier the rules are keyed by.
        Activating a row dispatches and leaves the chooser open — the
        user runs one cleaner after another without reopening it, and
        the cleaner's own dialogs open above it. Closing the dialog any
        other way (Cancel, Escape, the header bar's close button)
        dispatches nothing — that is the cancel answer.
        """
        row = Adw.ActionRow()
        row.set_title(title)
        if subtitle:
            row.set_subtitle(subtitle)
        row.set_name(response_id)
        row.set_activatable(True)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))

        def on_activated(*_args):
            self._on_package_cleanup_chosen(response_id)

        row.connect("activated", on_activated)
        return row

    def _on_package_cleanup_chosen(self, response):
        if response == "app-leftovers":
            self.on_app_leftovers_clicked()
            return
        if response == "system-leftovers":
            self.on_system_leftovers_clicked()
            return
        if response == "cleanup-residuals":
            self.on_cleanup_residuals_clicked()
            return
        rule = cleanup_rules.get_rule(response)
        if rule is None:
            return  # "cancel" — or anything that is not a catalogue rule

        if rule.scope == cleanup_rules.SCOPE_USER:
            self._start_user_cleanup(rule)
        else:
            self._start_system_cleanup(rule)

    def _start_user_cleanup(self, rule):
        """Preview and delete a user-scoped rule in-process (§13.5).

        No helper and no polkit: the walk only ever touches this user's
        files, so the gate, the confirmation and the keep list from
        Settings are the whole safety story.
        """
        values = settings.current()
        effective = cleanup.apply_overrides(
            rule, min_age_hours=values["cleanup_min_age_hours"]
        )
        keep = tuple(values["cleanup_keep_paths"])

        flow = self.window.begin_flow("cleanup")
        if flow is None:
            return

        dialog = TaskProgressDialog(self.window, "Measuring reclaimable space")
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(f"Measuring {rule.title}…")

        run_async(
            lambda: self._user_cleanup_preview_worker(
                flow, dialog, effective, keep
            ),
            on_error=lambda error: self.window._worker_failed(
                "cleanup preview", error
            ),
            name="cleanup-preview",
        )

    def _user_cleanup_preview_worker(self, flow, dialog, rule, keep):
        try:
            preview = cleanup.preview_walk(rule, keep=keep)
            error_message = ""
        except OSError as error:
            preview = None
            error_message = str(error)

        GLib.idle_add(
            self._on_user_cleanup_preview_finished,
            flow,
            dialog,
            rule,
            keep,
            preview,
            error_message,
        )

    def _on_user_cleanup_preview_finished(
        self, flow, dialog, rule, keep, preview, error_message
    ):
        if preview is None:
            self.window._finish_flow(flow, "failed")
            self.window._close_flow_dialog(dialog, "failed", flow=flow)
            self.window.show_message(
                "Cleanup check failed",
                f"Could not measure {rule.title}: {error_message}",
                Gtk.MessageType.ERROR,
            )
            return False

        # The measuring dialog is done; the flow waits for consent, so
        # the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if preview.empty:
            self.window.show_message(
                "Nothing to clean up",
                f"{rule.title} has nothing to remove right now.",
                Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        if preview.capped:
            # The delete pass refuses a capped preview too (nothing would
            # be removed), so say that now instead of offering a
            # confirmation that cannot do anything.
            self.window.show_message(
                "Too many files to clean",
                f"{rule.title} holds more than the safety limit "
                f"({rule.max_files} files). Nothing was deleted.",
                Gtk.MessageType.WARNING,
            )
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)
            return False

        lines = [preview.describe(), "", rule.summary]
        if keep:
            lines += ["", "Keep list: " + ", ".join(keep)]
        message = "\n".join(lines)

        def do_clean():
            flow.start_running()
            dialog = TaskProgressDialog(self.window, rule.title)
            self.window.coordinator.attach_dialog(dialog)
            dialog.connect(
                "closed", lambda *_args: self.window._release_flow(flow)
            )
            dialog.present(self.window)
            dialog.set_status(f"Cleaning {rule.title}…")
            run_async(
                lambda: self._user_cleanup_worker(
                    flow, dialog, rule, keep
                ),
                on_error=lambda error: self.window._worker_failed(
                    "cleanup", error
                ),
                name="cleanup",
            )

        def do_decline():
            # Nothing has been modified: the flow ends right here.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)

        flow.ask_confirmation()
        self.window._show_confirm_dialog(
            f"Clean {rule.title}?",
            message,
            "Clean",
            do_clean,
            on_decline=do_decline,
        )
        return False

    def _user_cleanup_worker(self, flow, dialog, rule, keep):
        error_message = ""
        try:
            deleted = cleanup.delete_walk(rule, keep=keep)
        except OSError as error:
            deleted = None
            error_message = str(error)

        GLib.idle_add(
            self._on_user_cleanup_finished,
            flow,
            dialog,
            rule,
            deleted,
            error_message,
        )

    def _on_user_cleanup_finished(
        self, flow, dialog, rule, deleted, error_message
    ):
        if deleted is None:
            success = False
            detail = error_message
        else:
            # A capped delete pass removes nothing, so it is a refusal,
            # not a partial success.
            success = not deleted.capped or deleted.files > 0
            detail = (
                "The safety cap was reached mid-delete; "
                f"{deleted.files} file(s) were removed."
            )
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"CLEAN_USER rule={rule.rule_id} ok={success} "
            f"files={deleted.files if deleted else 0} "
            f"bytes={deleted.bytes if deleted else 0} "
            f"message={(detail if not success else error_message)[:200]}"
        )
        if dialog is None:
            self.window._release_flow(flow)
            return False

        if not success:
            # Kept open for review; the "closed" handler releases the gate.
            dialog.finish_failure(f"{rule.title} failed:\n{detail}")
            return False

        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.window.show_message(
            "Cleanup finished",
            f"Removed {deleted.files} file(s), "
            f"{cleanup.format_bytes(deleted.bytes)}.",
            Gtk.MessageType.INFO,
        )
        return False

    # ------------------------------------------------------------
    # Leftover files of uninstalled applications (§13.6)
    # ------------------------------------------------------------

    def on_app_leftovers_clicked(self, button=None):
        """Find the folders uninstalled applications left behind.

        The scan runs in one worker; the picker and the confirmation
        follow on the main loop. Everything stays in-process — these are
        this user's own folders, so there is no helper and no polkit —
        and the Settings controls apply before anything is offered.
        """
        flow = self.window.begin_flow("app leftovers")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window, "Looking for leftover files"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Checking for folders left by applications that are no "
            "longer installed…"
        )
        values = settings.current()
        keep = tuple(values["cleanup_keep_paths"])
        min_age_hours = values["cleanup_min_age_hours"]
        run_async(
            lambda: self._app_leftover_scan_worker(
                flow, dialog, keep, min_age_hours
            ),
            on_error=lambda error: self.window._worker_failed(
                "leftover file check", error
            ),
            name="app-leftover-scan",
        )

    def _app_leftover_scan_worker(self, flow, dialog, keep, min_age_hours):
        try:
            leftovers, warnings = app_leftovers.find_leftovers(
                keep=keep, min_age_hours=min_age_hours
            )
        except OSError as error:
            # ASYNC-1: the scan's failures arrive as curated sentences;
            # the dialog is already gone, so they ride along as notes.
            leftovers, warnings = [], [str(error)]
        GLib.idle_add(
            self._on_app_leftover_scan_finished,
            flow,
            dialog,
            leftovers,
            warnings,
            keep,
            min_age_hours,
        )

    def _on_app_leftover_scan_finished(
        self, flow, dialog, leftovers, warnings, keep, min_age_hours
    ):
        # The measuring dialog is done; the flow waits for consent, so
        # the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if not leftovers:
            body = (
                "No folders left by uninstalled applications were found."
            )
            if warnings:
                body += "\n\n" + "\n".join(warnings)
            self.window.show_message(
                "No leftover files",
                body,
                Gtk.MessageType.WARNING
                if warnings
                else Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        notes = [
            "A folder is offered only when the system's own records "
            "show its application is gone: a removed package with the "
            "exact same name, or an uninstalled Flatpak or Snap app.",
            "Removal is permanent: these files are not moved to the "
            "Trash and cannot be undone.",
            "Only files inside the selected folders are removed; each "
            "folder itself goes once it is empty.",
            "Folders in your Settings keep list are never offered, and "
            "the minimum file age applies.",
        ]

        selection = LeftoverSelection(leftovers)
        plan = ConfirmPlanDialog(
            self.window,
            f"Remove leftover files from {len(leftovers)} app(s)?",
            heading=(
                "These folders belong to applications that are no "
                "longer installed. Nothing has been deleted yet — "
                "select the folders to remove."
            ),
            warnings=warnings or None,
            notes=notes,
            extra_widget=selection,
            confirm_label="Remove",
            destructive=True,
            on_confirm=None,
        )

        def space_estimate():
            total = sum(item.bytes for item in selection.selected())
            return (
                "Estimated space to be freed: "
                f"{cleanup.format_bytes(total)}"
            )

        plan.set_disk_estimate(space_estimate())

        def on_selection_changed():
            plan.set_disk_estimate(space_estimate())
            plan.set_blocked(
                None
                if selection.selected()
                else "Select at least one folder."
            )

        selection.on_changed = on_selection_changed

        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self._start_app_leftover_removal(
                flow, selection, keep, min_age_hours
            ),
        )
        plan._on_confirm = on_confirm
        connect_closed(plan)
        plan.present(self.window)
        return False

    def _start_app_leftover_removal(
        self, flow, selection, keep, min_age_hours
    ):
        """Consent given: delete the selected folders off the main loop."""
        selected = selection.selected()
        if not selected:
            # The confirm button is blocked with nothing checked, so
            # this only guards a defensive call: a consent that already
            # happened must never leave the flow waiting for another.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)
            return
        flow.start_running()
        dialog = TaskProgressDialog(
            self.window, "Removing leftover files"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect(
            "closed", lambda *_args: self.window._release_flow(flow)
        )
        dialog.present(self.window)
        dialog.set_status("Removing leftover files…")
        run_async(
            lambda: self._app_leftover_remove_worker(
                flow, dialog, selected, keep, min_age_hours
            ),
            on_error=lambda error: self.window._worker_failed(
                "leftover file removal", error
            ),
            name="app-leftover-remove",
        )

    def _app_leftover_remove_worker(
        self, flow, dialog, selected, keep, min_age_hours
    ):
        # Re-verify right before deleting: the confirmation can sit open
        # while the system changes around it (a terminal running
        # apt install is enough), and a folder whose application came
        # back must survive.
        still_left, warnings = app_leftovers.reverify(selected)
        results = []
        for leftover in still_left:
            ok, count, size, message = app_leftovers.clean(
                leftover, keep=keep, min_age_hours=min_age_hours
            )
            results.append((leftover, ok, count, size, message))
        GLib.idle_add(
            self._on_app_leftover_remove_finished,
            flow,
            dialog,
            results,
            warnings,
        )

    def _on_app_leftover_remove_finished(
        self, flow, dialog, results, warnings
    ):
        ok_results = [result for result in results if result[1]]
        failed = [result for result in results if not result[1]]
        files = sum(result[2] for result in ok_results)
        freed = sum(result[3] for result in ok_results)
        folders = len(ok_results)
        # Caveats (a capped pass, unreadable entries) and re-verify skips
        # belong with the result either way.
        notes = warnings + [
            result[4] for result in ok_results if result[4]
        ]

        _log_action(
            f"CLEAN_APP_LEFTOVERS ok={not failed} folders={folders} "
            f"files={files} bytes={freed} "
            f"message={('; '.join(notes) or '-')[:200]}"
        )

        if failed:
            # Kept open for review; the "closed" handler releases the
            # gate. The folders that *were* cleaned are reported in the
            # same sentence — a partial clean is not a silent one.
            self.window._finish_flow(flow, "failed")
            if ok_results:
                detail = (
                    f"Removed {files} file(s) from {folders} folder(s), "
                    "but some folders could not be cleaned:"
                )
            else:
                detail = "Some folders could not be cleaned:"
            detail += "\n" + "\n".join(
                f"{result[0].path}: {result[4]}" for result in failed
            )
            if notes:
                detail += "\n\n" + "\n".join(notes)
            dialog.finish_failure(detail)
            return False

        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        if folders:
            title = "Leftover files removed"
            body = (
                f"Removed {files} file(s), "
                f"{cleanup.format_bytes(freed)} from {folders} folder(s)."
            )
        else:
            # Everything was skipped by the re-verify; the warnings say
            # why, so nothing was deleted and nothing went wrong.
            title = "Nothing to remove"
            body = "Nothing was removed."
        if notes:
            body += "\n\n" + "\n".join(notes)
        self.window.show_message(title, body, Gtk.MessageType.INFO)
        return False

    # ------------------------------------------------------------
    # System-scope leftovers (roadmap §14 N-9)
    # ------------------------------------------------------------

    def on_system_leftovers_clicked(self, button=None):
        """Find folders uninstalled apps left *outside* this user's home.

        System Flatpak and snap data and other users' folders are not
        readable from here, so the preview itself runs through the root
        helper — one polkit prompt to measure, another to delete the
        confirmed set — and both sides measure with the same shared
        code, bound to the plan the user confirmed.
        """
        flow = self.window.begin_flow("system leftovers")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window, "Looking for system leftover files"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Checking for folders left by applications that are no "
            "longer installed…"
        )
        keep = tuple(settings.current()["cleanup_keep_paths"])
        run_async(
            lambda: self._system_leftover_scan_worker(flow, dialog, keep),
            on_error=lambda error: self.window._worker_failed(
                "system leftover check", error
            ),
            name="system-leftover-scan",
        )

    def _system_leftover_scan_worker(self, flow, dialog, keep):
        # A missing helper or a dismissed authentication propagates to
        # run_async's on_error, which finishes the dialog and the flow
        # the same way every other helper-backed worker does.
        rows, warnings = list_leftovers_system()
        leftovers = [
            app_leftovers.Leftover(
                path=str(row.get("path") or ""),
                kind=str(row.get("kind") or ""),
                name=str(row.get("name") or ""),
                files=int(row.get("files") or 0),
                bytes=int(row.get("bytes") or 0),
            )
            for row in rows
            if row.get("path")
        ]
        # The keep list is this user's, so it applies here and never
        # travels: the root side only ever deletes confirmed paths.
        leftovers = system_leftovers.filter_kept(leftovers, keep)
        GLib.idle_add(
            self._on_system_leftover_scan_finished,
            flow,
            dialog,
            leftovers,
            warnings,
        )

    def _on_system_leftover_scan_finished(
        self, flow, dialog, leftovers, warnings
    ):
        # The measuring dialog is done; the flow waits for consent, so
        # the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if not leftovers:
            body = (
                "No folders left by uninstalled applications were found "
                "outside your home."
            )
            if warnings:
                body += "\n\n" + "\n".join(warnings)
            self.window.show_message(
                "No leftover files",
                body,
                Gtk.MessageType.WARNING
                if warnings
                else Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        notes = [
            "These folders live outside your home, so Appector measured "
            "them as root: the same records decide — a removed package "
            "with the exact same name, or an uninstalled Flatpak or Snap "
            "app.",
            "You will be asked for your administrator password twice: "
            "once to measure, once to delete the confirmed folders.",
            "Removal is permanent: these files are not moved to the "
            "Trash and cannot be undone.",
            "Folders in your Settings keep list are never offered, and "
            "the minimum file age applies.",
        ]

        selection = LeftoverSelection(leftovers)
        plan_dialog = ConfirmPlanDialog(
            self.window,
            f"Remove leftover files from {len(leftovers)} app(s)?",
            heading=(
                "These folders belong to applications that are no "
                "longer installed. Nothing has been deleted yet — "
                "select the folders to remove."
            ),
            warnings=warnings or None,
            notes=notes,
            extra_widget=selection,
            confirm_label="Remove",
            destructive=True,
            on_confirm=None,
        )

        def space_estimate():
            total = sum(item.bytes for item in selection.selected())
            return (
                "Estimated space to be freed: "
                f"{cleanup.format_bytes(total)}"
            )

        plan_dialog.set_disk_estimate(space_estimate())

        def on_selection_changed():
            plan_dialog.set_disk_estimate(space_estimate())
            plan_dialog.set_blocked(
                None
                if selection.selected()
                else "Select at least one folder."
            )

        selection.on_changed = on_selection_changed

        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self._start_system_leftover_removal(
                flow, selection
            ),
        )
        plan_dialog._on_confirm = on_confirm
        connect_closed(plan_dialog)
        plan_dialog.present(self.window)
        return False

    def _start_system_leftover_removal(self, flow, selection):
        """Consent given: delete the confirmed set through the helper."""
        selected = selection.selected()
        if not selected:
            # The confirm button is blocked with nothing checked, so this
            # only guards a defensive call: a consent that already
            # happened must never leave the flow waiting for another.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)
            return
        flow.start_running()
        # Built while the numbers are on screen: the helper re-measures
        # root-side and refuses when the set or the amounts drifted.
        plan = system_leftovers.build_plan(selected)

        dialog = TaskProgressDialog(
            self.window, "Removing leftover files"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect(
            "closed", lambda *_args: self.window._release_flow(flow)
        )
        dialog.present(self.window)
        dialog.set_status("Removing leftover files…")
        run_async(
            lambda: self._system_leftover_remove_worker(
                flow, dialog, selected, plan
            ),
            on_error=lambda error: self.window._worker_failed(
                "system leftover removal", error
            ),
            name="system-leftover-remove",
        )

    def _system_leftover_remove_worker(self, flow, dialog, selected, plan):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = clean_leftovers_system(
                [item.path for item in selected],
                plan,
                output_callback=output_callback,
            )
        except (HelperUnavailable, HelperProtocolError) as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self._on_system_leftover_remove_finished,
            flow,
            dialog,
            result,
            error_message,
        )

    def _on_system_leftover_remove_finished(
        self, flow, dialog, result, error_message
    ):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"CLEAN_LEFTOVERS_SYSTEM ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is None:
            self.window._release_flow(flow)
            return False

        if not success:
            detail = error_message if result is None else result.message
            # Kept open for review; the "closed" handler releases the gate.
            dialog.finish_failure(
                f"Removing leftover files failed:\n{detail}"
            )
            return False

        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.window.show_message(
            "Leftover files removed",
            result.message,
            Gtk.MessageType.INFO,
        )
        return False

    # ------------------------------------------------------------
    # Disabled Snap revisions (roadmap §14 N-10)
    # ------------------------------------------------------------

    def on_snap_revisions_clicked(self, snap_name=None):
        """Offer one snap's superseded revisions for removal (N-10).

        The Tools page lists them read-only; this flow re-lists them
        live, shows the revision IDs and their sizes first (§13.4:
        "showing revision IDs first"), and deletes through the root
        helper — snapd's own ``snap remove --revision``, bound to
        exactly what the confirmation showed.
        """
        flow = self.window.begin_flow("snap revisions")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window, "Checking disabled Snap revisions"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status("Listing disabled revisions…")
        run_async(
            lambda: self._snap_revision_scan_worker(flow, dialog, snap_name),
            on_error=lambda error: self.window._worker_failed(
                "Snap revision check", error
            ),
            name="snap-revision-scan",
        )

    def _snap_revision_scan_worker(self, flow, dialog, snap_name):
        # OSError (no snap, snapd stopped, a failed command) propagates
        # to on_error: nothing is ever offered from a list that could
        # not be read.
        pairs = snap_revisions.list_disabled()
        if snap_name:
            pairs = [
                item for item in pairs if item[0] == str(snap_name)
            ]
        GLib.idle_add(
            self._on_snap_revision_scan_finished, flow, dialog, pairs
        )

    def _on_snap_revision_scan_finished(self, flow, dialog, pairs):
        # Measuring done; the flow waits for consent, so the gate stays
        # closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if not pairs:
            self.window.show_message(
                "No disabled revisions",
                "Snap keeps no superseded revisions to remove — every "
                "snap is on its active revision.",
                Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        selected = [
            f"{name} — revision {revision} "
            f"({cleanup.format_bytes(snap_revisions.revision_bytes(name, revision))})"
            for name, revision in pairs
        ]
        names = sorted({name for name, _revision in pairs})
        if len(names) == 1:
            title = (
                f"Remove {len(pairs)} disabled revision(s) of "
                f"{names[0]}?"
            )
        else:
            title = f"Remove {len(pairs)} disabled Snap revisions?"

        plan_dialog = ConfirmPlanDialog(
            self.window,
            title,
            heading=(
                "These are superseded revisions Snap keeps only for "
                "rollback. Nothing has been removed yet."
            ),
            selected=selected,
            notes=[
                "Removing a disabled revision means `snap revert` can "
                "no longer go back to it; the snap keeps running on "
                "its active revision, untouched.",
                "Appector runs Snap's own remove command as "
                "administrator — Snap files are never deleted by hand.",
                "You will be asked for your administrator password "
                "once.",
            ],
            confirm_label="Remove",
            destructive=True,
            on_confirm=None,
        )

        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self._start_snap_revision_removal(
                flow, pairs
            ),
        )
        plan_dialog._on_confirm = on_confirm
        connect_closed(plan_dialog)
        # U2: the consent button waits on the estimate — and this plan
        # frees real space (the superseded payload files), so measure
        # it from the same source the selection line already used.
        plan_dialog.set_disk_estimate(
            "Estimated space to be freed: "
            + cleanup.format_bytes(
                sum(
                    snap_revisions.revision_bytes(name, revision)
                    for name, revision in pairs
                )
            )
        )
        plan_dialog.present(self.window)
        return False

    def _start_snap_revision_removal(self, flow, pairs):
        """Consent given: delete the confirmed revisions via the helper."""
        if not pairs:
            # The confirm button only ever opens with a list, so this
            # guards a defensive call: a consent that already happened
            # must never leave the flow waiting for another.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)
            return
        flow.start_running()
        # Built while the IDs are on screen: the helper re-lists the
        # disabled set root-side and refuses any drift.
        plan = snap_revisions.build_plan(pairs)

        dialog = TaskProgressDialog(
            self.window, "Removing disabled revisions"
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect(
            "closed", lambda *_args: self.window._release_flow(flow)
        )
        dialog.present(self.window)
        dialog.set_status("Removing disabled revisions…")
        run_async(
            lambda: self._snap_revision_remove_worker(
                flow, dialog, pairs, plan
            ),
            on_error=lambda error: self.window._worker_failed(
                "Snap revision removal", error
            ),
            name="snap-revision-remove",
        )

    def _snap_revision_remove_worker(self, flow, dialog, pairs, plan):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = remove_snap_revisions(
                [
                    snap_revisions.pair(name, revision)
                    for name, revision in pairs
                ],
                plan,
                output_callback=output_callback,
            )
        except (HelperUnavailable, HelperProtocolError) as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self._on_snap_revision_remove_finished,
            flow,
            dialog,
            result,
            error_message,
        )

    def _on_snap_revision_remove_finished(
        self, flow, dialog, result, error_message
    ):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"REMOVE_SNAP_REVISION ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is None:
            self.window._release_flow(flow)
            return False

        if not success:
            detail = error_message if result is None else result.message
            # Kept open for review; the "closed" handler releases the gate.
            dialog.finish_failure(
                f"Removing disabled revisions failed:\n{detail}"
            )
            return False

        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.window.show_message(
            "Disabled revisions removed",
            result.message,
            Gtk.MessageType.INFO,
        )
        return False

    def _start_system_cleanup(self, rule):
        flow = self.window.begin_flow("cleanup")
        if flow is None:
            return

        dialog = TaskProgressDialog(self.window, "Measuring reclaimable space")
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(f"Measuring {rule.title}…")

        run_async(
            lambda: self._package_cleanup_preview_worker(flow, dialog, rule),
            on_error=lambda error: self.window._worker_failed(
                "package cleanup preview", error
            ),
            name="cleanup-preview",
        )

    def _package_cleanup_preview_worker(self, flow, dialog, rule):
        try:
            preview = cleanup.measure(rule)
            error_message = ""
        except OSError as error:
            preview = None
            error_message = str(error)

        GLib.idle_add(
            self._on_package_cleanup_preview_finished,
            flow,
            dialog,
            rule,
            preview,
            error_message,
        )

    def _on_package_cleanup_preview_finished(
        self, flow, dialog, rule, preview, error_message
    ):
        if preview is None:
            self.window._finish_flow(flow, "failed")
            self.window._close_flow_dialog(dialog, "failed", flow=flow)
            self.window.show_message(
                "Cleanup check failed",
                f"Could not measure {rule.title}: {error_message}",
                Gtk.MessageType.ERROR,
            )
            return False

        # The measuring dialog is done; the flow waits for consent, so
        # the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if preview.empty:
            self.window.show_message(
                "Nothing to clean up",
                f"{rule.title} has nothing to remove right now.",
                Gtk.MessageType.INFO,
            )
            self.window._finish_flow(flow, "ok")
            self.window._release_flow(flow)
            return False

        # Built while the numbers are on screen: the helper re-measures
        # root-side and refuses when reality grew past this plan.
        plan = cleanup.build_plan(rule, preview)

        lines = [preview.describe(), "", rule.summary]
        if rule.rule_id == "apt-lists":
            lines += [
                "",
                "Afterwards Appector and APT show no available updates "
                "until the package lists are updated again.",
            ]
        message = "\n".join(lines)

        def do_clean():
            flow.start_running()
            dialog = TaskProgressDialog(self.window, rule.title)
            self.window.coordinator.attach_dialog(dialog)
            dialog.connect(
                "closed", lambda *_args: self.window._release_flow(flow)
            )
            dialog.present(self.window)
            dialog.set_status(f"Cleaning {rule.title}…")
            run_async(
                lambda: self._package_cleanup_worker(flow, dialog, rule, plan),
                on_error=lambda error: self.window._worker_failed(
                    "cleanup", error
                ),
                name="cleanup",
            )

        def do_decline():
            # Nothing has mutated the system: the flow ends right here.
            self.window._finish_flow(flow, "cancelled")
            self.window._release_flow(flow)

        flow.ask_confirmation()
        self.window._show_confirm_dialog(
            f"Clean {rule.title}?",
            message,
            "Clean",
            do_clean,
            on_decline=do_decline,
        )
        return False

    def _package_cleanup_worker(self, flow, dialog, rule, plan):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = clean_apt(
                rule.rule_id, plan, output_callback=output_callback
            )
        except HelperUnavailable as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self._on_package_cleanup_finished,
            flow,
            dialog,
            rule,
            result,
            error_message,
        )

    def _on_package_cleanup_finished(
        self, flow, dialog, rule, result, error_message
    ):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"CLEAN_APT rule={rule.rule_id} ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is None:
            self.window._release_flow(flow)
            return False

        if not success:
            detail = error_message if result is None else result.message
            # Kept open for review; the "closed" handler releases the gate.
            dialog.finish_failure(f"{rule.title} failed:\n{detail}")
            return False

        self.window._close_flow_dialog(dialog, "ok", flow=flow)
        self.window.reload()
        self.window.show_message(
            "Cleanup finished", result.message, Gtk.MessageType.INFO
        )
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
            # Same name the chooser row and the docs use (§13.11): one
            # vocabulary from shortcut to dialog.
            title="Residual configurations",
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
                "These cleanup tools may permanently remove packages, "
                "runtimes, and their data. Before every purge Appector "
                "copies the affected configuration files into a purge "
                "backup (newest "
                f"{RESIDUAL_PURGE_BACKUP_KEEP} kept); restore them from "
                "this window with 'Undo last purge…' or "
                "'Restore conffiles…'. App data of removed apps is "
                "not backed up. Review every preview carefully; proceed "
                "only if you understand the changes."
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
            "dpkg configuration files. Each complete backup can restore its "
            "files with 'Restore conffiles…'."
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

        undo_button = Gtk.Button(label="Undo last purge…")
        undo_button.set_tooltip_text(
            "Restore the configuration files of the most recent purge from "
            "its pre-purge backup (as root, after confirmation)."
        )
        undo_button.set_sensitive(backup_count > 0)

        prune_button.connect("clicked", on_prune_clicked)
        browse_button.connect(
            "clicked",
            lambda _button: self.on_show_purge_backups_clicked(dialog),
        )
        undo_button.connect(
            "clicked", lambda _button: self.on_undo_last_purge_clicked()
        )
        backup_row.append(backup_label)
        backup_row.append(browse_button)
        backup_row.append(undo_button)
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
                "Backups Appector made before purging residual APT "
                "configuration. Each complete backup below can restore its "
                "configuration files back to their original system paths "
                "(as root, after confirmation). To inspect one manually, "
                "check the manifest record, confirm the target path is "
                "correct, and copy the saved file back with the recorded "
                "ownership and mode."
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

        if status == "complete" and packages:
            restore_button = Gtk.Button(label="Restore conffiles…")
            restore_button.set_tooltip_text(
                "Copy the configuration files saved by this backup back to "
                "their original system paths (as root, after confirmation). "
                "Only allowlisted system paths are written."
            )
            restore_button.connect(
                "clicked",
                lambda _button, s=summary: self.on_restore_purge_backup_clicked(
                    s
                ),
            )
            box.append(restore_button)

        expander.set_child(box)
        return expander

    # ------------------------------------------------------------
    # Conffile restore / undo / repository enable (roadmap Phase 6,
    # items 6.4e, 6.4g and 6.4f): the GUI half of the three plan-bound
    # helper actions. Each previews the exact transaction, waits for
    # consent behind the flow gate, then runs the helper off the main
    # loop — the same pipeline every other mutation uses.
    # ------------------------------------------------------------

    def on_restore_purge_backup_clicked(self, summary, parent=None):
        """Restore one pre-purge backup's conffiles (helper 6.4e).

        Reached from the backup browser. The plan binds the package set;
        the helper resolves the backup directory and writes only into the
        allowlisted system paths.
        """
        packages = [str(p) for p in (summary.get("packages") or []) if p]
        path = summary.get("path")
        if not packages or not path:
            self.window.show_message(
                "Nothing to restore",
                "This backup records no packages, so there is nothing to "
                "restore from it.",
                Gtk.MessageType.INFO,
            )
            return False

        flow = self.window.begin_flow("conffile restore")
        if flow is None:
            return False

        plan = Plan(
            action="restore-conffiles",
            package_ids=list(packages),
            removed_preview=[],
            text=f"Restore conffiles from {summary.get('name') or path}",
        )
        self._show_conffile_restore_plan(flow, summary, packages, str(path), plan)
        return False

    def _show_conffile_restore_plan(self, flow, summary, packages, backup_dir,
                                    plan):
        files = summary.get("files") or []
        paths = [str(r.get("path")) for r in files if r.get("path")]
        notes = [
            f"Backup: {summary.get('name') or backup_dir}",
            f"Created: {summary.get('created_at') or 'unknown'}",
            "",
            "Appector (as root) copies the saved configuration files back to "
            "the paths recorded in this backup. Only paths under /etc/, "
            "/usr/share/, /usr/lib/, /lib/, /bin/ and /sbin/ are written; "
            "anything else is skipped.",
            "",
            f"{len(packages)} package(s), {len(paths)} file(s) recorded:",
            "",
            *[f"• {path}" for path in paths[:40]],
        ]
        if len(paths) > 40:
            notes.append(f"• …and {len(paths) - 40} more")

        dialog = ConfirmPlanDialog(
            self.window,
            f"Restore conffiles from {summary.get('name') or 'backup'}?",
            heading=(
                "The configuration files saved by this pre-purge backup will "
                "be copied back to their original system paths."
            ),
            selected=packages,
            warnings=[
                "Files already at those paths will be overwritten with the "
                "backed-up versions."
            ],
            notes=notes,
            confirm_label="Restore",
            destructive=True,
            on_confirm=None,
        )
        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self.start_restore_conffiles(
                flow, packages, plan, backup_dir
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
        # U2: the consent button waits on the estimate, and this
        # operation writes files back — say so instead of spinning.
        dialog.set_disk_estimate(
            "No space is freed — configuration files are restored, "
            "not deleted."
        )
        dialog.present(self.window)

    def start_restore_conffiles(self, flow, packages, plan, backup_dir):
        if not flow.terminal and flow.state is FlowState.AWAITING_CONFIRMATION:
            flow.start_running()

        dialog = TaskProgressDialog(
            self.window, "Restoring configuration files", flow=flow
        )
        self.window.coordinator.attach_dialog(dialog)
        # The summary stays on screen for review: the gate releases when
        # the user closes the dialog.
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status("Restoring conffiles from the pre-purge backup…")

        run_async(
            lambda: self.restore_conffiles_worker(
                flow, dialog, packages, plan, backup_dir
            ),
            on_error=lambda error: self.window._worker_failed(
                "conffile restore", error
            ),
            name="restore-conffiles",
        )

    def restore_conffiles_worker(self, flow, dialog, packages, plan,
                                 backup_dir):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = restore_conffiles(
                packages,
                plan,
                backup_dir=backup_dir,
                output_callback=output_callback,
            )
        except HelperUnavailable as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self.on_restore_conffiles_finished, flow, dialog, result,
            error_message,
        )

    def on_restore_conffiles_finished(self, flow, dialog, result,
                                      error_message):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"CONFFILE_RESTORE ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is not None:
            if result is None:
                dialog.finish_failure(f"Restore failed:\n{error_message}")
            elif result.ok:
                dialog.finish_results(result.message)
            else:
                dialog.finish_failure(f"Restore failed:\n{result.message}")
        return False

    # -- undo the last purge (roadmap Phase 6, item 6.4g) ---------------

    def on_undo_last_purge_clicked(self, button=None):
        """Undo the newest purge from its pre-purge backup (helper 6.4g).

        The helper resolves the newest root-owned backup containing the
        packages root-side, so no user-writable setting decides where root
        reads from; the GUI only previews which packages that is.
        """
        try:
            summaries = get_purge_backup_summaries()
        except Exception as error:
            self.window.show_message(
                "Undo unavailable", str(error), Gtk.MessageType.ERROR
            )
            return False

        newest = next(
            (s for s in summaries if s.get("packages") and s.get("path")),
            None,
        )
        if newest is None:
            self.window.show_message(
                "Nothing to undo",
                "No pre-purge backup with packages is available, so there "
                "is nothing to undo.",
                Gtk.MessageType.INFO,
            )
            return False

        packages = [str(p) for p in newest["packages"] if p]
        flow = self.window.begin_flow("undo purge")
        if flow is None:
            return False

        plan = Plan(
            action="undo-last-operation",
            package_ids=list(packages),
            removed_preview=[],
            text=f"Undo last purge ({newest.get('name') or 'backup'})",
        )
        self._show_undo_plan(flow, newest, packages, plan)
        return False

    def _show_undo_plan(self, flow, summary, packages, plan):
        files = summary.get("files") or []
        paths = [str(r.get("path")) for r in files if r.get("path")]
        notes = [
            f"Backup: {summary.get('name') or summary.get('path')}",
            f"Created: {summary.get('created_at') or 'unknown'}",
            "",
            "Appector (as root) restores the configuration files saved by "
            "this purge's pre-purge backup to their original system paths. "
            "Only allowlisted system paths are written.",
            "",
            f"{len(packages)} package(s), {len(paths)} file(s) recorded:",
            "",
            *[f"• {path}" for path in paths[:40]],
        ]
        if len(paths) > 40:
            notes.append(f"• …and {len(paths) - 40} more")

        dialog = ConfirmPlanDialog(
            self.window,
            "Undo the last purge?",
            heading=(
                "The configuration files saved before the most recent purge "
                "will be copied back to their original system paths."
            ),
            selected=packages,
            warnings=[
                "Files already at those paths will be overwritten with the "
                "backed-up versions.",
                "Packages purged after this backup are not affected.",
            ],
            notes=notes,
            confirm_label="Undo purge",
            destructive=True,
            on_confirm=None,
        )
        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self.start_undo_last_purge(
                flow, packages, plan
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
        # U2: same as the conffile restore — files come back, none go
        # away, so the row must not wait for a measurement.
        dialog.set_disk_estimate(
            "No space is freed — the saved configuration files are "
            "restored."
        )
        dialog.present(self.window)

    def start_undo_last_purge(self, flow, packages, plan):
        if not flow.terminal and flow.state is FlowState.AWAITING_CONFIRMATION:
            flow.start_running()

        dialog = TaskProgressDialog(
            self.window, "Undoing the last purge", flow=flow
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status("Restoring conffiles from the last purge backup…")

        run_async(
            lambda: self.undo_last_purge_worker(flow, dialog, packages, plan),
            on_error=lambda error: self.window._worker_failed(
                "undo purge", error
            ),
            name="undo-last-purge",
        )

    def undo_last_purge_worker(self, flow, dialog, packages, plan):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = undo_last_operation(
                packages, plan, output_callback=output_callback
            )
        except HelperUnavailable as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self.on_undo_last_purge_finished, flow, dialog, result,
            error_message,
        )

    def on_undo_last_purge_finished(self, flow, dialog, result,
                                    error_message):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"UNDO_PURGE ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is not None:
            if result is None:
                dialog.finish_failure(f"Undo failed:\n{error_message}")
            elif result.ok:
                dialog.finish_results(result.message)
            else:
                dialog.finish_failure(f"Undo failed:\n{result.message}")
        return False

    # -- enable an APT repository (roadmap Phase 6, item 6.4f) ----------

    @staticmethod
    def _validate_repo_url(value, field):
        """Client-side mirror of the helper's URL rule (6.4f).

        Returns an error sentence, or None when the URL is acceptable. The
        helper re-validates root-side; this only saves the user a polkit
        prompt for a URL that could never run.
        """
        if not value:
            return f"The {field} is required."
        if len(value) > 512:
            return f"The {field} is too long (512 characters maximum)."
        if not APT_SOURCE_URL_RE.match(value):
            return (
                f"The {field} must be an HTTPS URL without spaces or "
                f"newlines: {value!r}"
            )
        return None

    def on_enable_apt_repo_clicked(self, button=None):
        """Ask for a repository URL, preview it, then enable it (helper 6.4f)."""
        dialog = Gtk.Dialog(
            transient_for=self.window,
            modal=True,
            title="Enable APT repository",
            default_width=560,
            default_height=340,
        )
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Continue", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_margin_top(14)
        content.set_margin_bottom(14)
        content.set_margin_start(14)
        content.set_margin_end(14)

        hint = Gtk.Label(
            label=(
                "Appector writes one entry to "
                "/etc/apt/sources.list.d/appector-extra.list as root. Only "
                "HTTPS URLs are accepted. Enabling another repository "
                "overwrites this entry. Refresh the package lists "
                "afterwards so the new source is used."
            )
        )
        hint.set_wrap(True)
        hint.set_xalign(0)
        hint.add_css_class("dim-label")
        content.append(hint)

        repo_entry = Gtk.Entry()
        repo_entry.set_placeholder_text("https://example.com/deb")
        repo_entry.set_hexpand(True)
        repo_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        repo_row.append(Gtk.Label(label="Repository URL"))
        repo_row.append(repo_entry)
        content.append(repo_row)

        key_entry = Gtk.Entry()
        key_entry.set_placeholder_text("https://example.com/key.asc (optional)")
        key_entry.set_hexpand(True)
        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        key_row.append(Gtk.Label(label="Signing key URL"))
        key_row.append(key_entry)
        content.append(key_row)

        def on_response(current, response):
            repo = repo_entry.get_text().strip()
            key = key_entry.get_text().strip()
            if response == Gtk.ResponseType.OK:
                error = self._validate_repo_url(repo, "repository URL")
                if error is None and key:
                    error = self._validate_repo_url(key, "signing key URL")
                if error is not None:
                    # Keep the dialog open so the URL can be corrected.
                    self.window.show_message(
                        "Invalid URL", error, Gtk.MessageType.ERROR
                    )
                    return
            current.destroy()
            if response == Gtk.ResponseType.OK:
                self._confirm_enable_apt_repo(repo, key or None)

        dialog.connect("response", on_response)
        dialog.present()
        return False

    def _confirm_enable_apt_repo(self, repo_url, keyring_url):
        flow = self.window.begin_flow("enable apt repo")
        if flow is None:
            return

        notes = [
            f"Repository: {repo_url}",
        ]
        if keyring_url:
            notes.append(f"Signing key: {keyring_url}")
        notes.extend([
            "",
            "Appector (as root) writes:",
            "",
            (
                f"deb [signed-by=/etc/apt/keyrings/…] {repo_url} stable main"
                if keyring_url
                else f"deb {repo_url} stable main"
            ),
            "",
            "to /etc/apt/sources.list.d/appector-extra.list. The signing key, "
            "when given, is downloaded before anything is written and both "
            "files are replaced atomically.",
        ])

        dialog = ConfirmPlanDialog(
            self.window,
            "Enable this APT repository?",
            heading=(
                "The repository above will be added to the system's APT "
                "sources as root."
            ),
            selected=[repo_url],
            warnings=[
                "Packages from this repository can then be installed with "
                "full system privileges.",
            ],
            notes=notes,
            confirm_label="Enable",
            destructive=True,
            on_confirm=None,
        )
        on_confirm, connect_closed = confirm_flow(
            self.window,
            flow,
            on_confirmed=lambda: self.start_enable_apt_repo(
                flow, repo_url, keyring_url
            ),
        )
        dialog._on_confirm = on_confirm
        connect_closed(dialog)
        # U2: the consent button waits on the estimate; adding a
        # package source frees nothing, so say exactly that.
        dialog.set_disk_estimate(
            "No space is freed — a package source is added."
        )
        dialog.present(self.window)

    def start_enable_apt_repo(self, flow, repo_url, keyring_url):
        if not flow.terminal and flow.state is FlowState.AWAITING_CONFIRMATION:
            flow.start_running()

        dialog = TaskProgressDialog(
            self.window, "Enabling APT repository", flow=flow
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status("Writing the repository as root…")

        run_async(
            lambda: self.enable_apt_repo_worker(
                flow, dialog, repo_url, keyring_url
            ),
            on_error=lambda error: self.window._worker_failed(
                "enable APT repository", error
            ),
            name="enable-apt-repo",
        )

    def enable_apt_repo_worker(self, flow, dialog, repo_url, keyring_url):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(dialog.append_output, line)

        error_message = ""
        try:
            result = enable_apt_repo(
                repo_url, keyring_url, output_callback=output_callback
            )
        except HelperUnavailable as error:
            result = None
            error_message = str(error)

        GLib.idle_add(
            self.on_enable_apt_repo_finished, flow, dialog, result,
            error_message,
        )

    def on_enable_apt_repo_finished(self, flow, dialog, result,
                                    error_message):
        success = result is not None and result.ok
        self.window._finish_flow(flow, "ok" if success else "failed")
        _log_action(
            f"ENABLE_APT_REPO ok={success} "
            f"message={(result.message if result else error_message)[:200]}"
        )
        if dialog is not None:
            if result is None:
                dialog.finish_failure(f"Could not enable the repository:\n{error_message}")
            elif result.ok:
                dialog.finish_results(result.message)
            else:
                dialog.finish_failure(
                    f"Could not enable the repository:\n{result.message}"
                )
        return False
