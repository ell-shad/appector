"""The file-install batch workflow: .deb review → install (A-01 extraction).

The window used to spread this workflow over nine methods in the
".deb installation" region: path classification hand-off, the deb
review worker and its per-package review dialog (consent), the batch
install with its progress dialog, and the outcome reporting. It lives
here now (R2 of the Phase 5 plan) and reaches the window only through
``self.window`` for the shared services: the flow gate, dialogs,
confirm helper, path classification, reload.

The window keeps ``on_install_clicked`` (window action),``open_install_files`` (app activation / file association) and
``start_install_files_batch`` (drop handler, lifecycle tests) as
one-line delegates; the flatpak dialog's AppImage confirmation calls
the controller directly.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

import shutil
from pathlib import Path

from gi.repository import Gio, GLib, Gtk

from ...actions import install_flatpak_ref_batch
from ..._proc import _log_action
from ...flow import FlowState
from ...managers.appimage import install_appimage_batch
from ...managers.flatpak import install_flatpak_app_id_batch
from ...managers.flatpak import install_flatpak_bundle_batch
from ...managers.deb import (
    AlreadyInstalledMessage,
    install_deb_batch,
    review_deb_batch,
)
from ..dialogs import confirm_flow
from ..progress_dialog import TaskProgressDialog
from ..review_dialogs import FlatpakRefReviewDialog
from ..tasks import run_async


class InstallFilesController:
    """The deb/flatpakref/AppImage file-install batch, owned end to end."""

    def __init__(self, window):
        self.window = window
        # Staged flatpakref review state, carried from the review step
        # to the batch worker (cleared once consumed).
        self._flatpakref_review = None
        self._flatpakref_staged = None
        self._flatpakref_reviewed_fields = None
        # One-shot "this batch finished" callback for a caller that needs
        # the outcome of the install it handed over (the 5.3 self-update
        # reports its restart toast here). Cleared the moment it runs —
        # or the moment the batch is abandoned — so it can never fire for
        # an unrelated later install, and bound to the flow it was
        # registered for so a batch that never started cannot leave a
        # hook behind either.
        self._completion_hook = None
        self._hook_flow = None

    def set_completion_hook(self, hook):
        """Register (or, with ``None``, clear) the one-shot finish hook."""
        self._completion_hook = hook
        self._hook_flow = None  # bound when the batch actually begins

    def _abandon_completion_hook(self, reason):
        """Report to the pending caller that its batch will never run.

        A declined or un-reviewable batch has no
        :meth:`on_install_files_batch_finished` to fire the hook, so the
        caller would otherwise wait for a completion that can never come
        (and keep its own "install in progress" state set forever).
        """
        hook, self._completion_hook = self._completion_hook, None
        self._hook_flow = None
        if hook is None:
            return
        try:
            hook(False, reason)
        except Exception as error:  # a hook must never break the report
            _log_action(
                f"INSTALL_HOOK_FAILED error={type(error).__name__}: {error}"
            )


    # ------------------------------------------------------------
    # .deb installation
    # ------------------------------------------------------------

    # ------------------------------------------------------------
    # .deb batch installation
    # ------------------------------------------------------------

    def on_install_clicked(self, button=None, initial_paths=None):
        self.window.install_dialog.show_install_dialog(button, initial_paths)

    def open_install_files(self, paths):
        """Open the install dialog for files passed via CLI / file association."""
        paths = [str(path) for path in (paths or []) if str(path or "").strip()]
        if not paths:
            return

        (
            deb_paths,
            flatpakref_paths,
            appimage_paths,
            flatpak_bundle_paths,
            unsupported,
        ) = self.window.install_dialog._classify_install_paths(paths)
        supported = (
            deb_paths
            + flatpakref_paths
            + appimage_paths
            + flatpak_bundle_paths
        )

        if unsupported:
            self.window.show_message(
                "Unsupported files",
                (
                    "Only .deb packages, .flatpakref and .flatpak files, "
                    "and .AppImage files can be opened with Appector:\n\n"
                    + "\n".join(unsupported)
                ),
                Gtk.MessageType.WARNING,
            )

        if supported:
            self.window.install_dialog.show_install_dialog(initial_paths=supported)


    def start_install_files_batch(
        self,
        deb_paths,
        flatpakref_paths,
        appimage_paths=None,
        flatpak_bundle_paths=None,
        user_install=True,
        delete_source=False,
        deb_review=None,
        flow=None,
    ):
        appimage_paths = appimage_paths or []
        flatpak_bundle_paths = flatpak_bundle_paths or []
        file_count = (
            len(deb_paths)
            + len(flatpakref_paths)
            + len(appimage_paths)
            + len(flatpak_bundle_paths)
        )
        if flow is None:
            # A fresh flow: choosing these files was the consent step.
            flow = self.window.begin_flow("installation")
            if flow is None:
                return
            flow.ask_confirmation()
            flow.start_running()
        elif not flow.terminal and flow.state is FlowState.AWAITING_CONFIRMATION:
            # Continuation of the deb-review flow: consent was recorded
            # when the user pressed Install on the review dialog.
            flow.start_running()
        dialog = TaskProgressDialog(
            self.window,
            "Installing apps",
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(
            f"Installing {file_count} package file(s)…"
        )

        run_async(
            lambda: self.install_files_batch_worker(
                flow,
                dialog,
                deb_paths,
                flatpakref_paths,
                appimage_paths,
                flatpak_bundle_paths,
                user_install,
                delete_source,
                deb_review,
            ),
            on_error=lambda error: self.window._worker_failed(
                "installation", error
            ),
            name="install-batch",
        )

    def _confirm_appimage_install(
        self,
        deb_paths,
        flatpakref_paths,
        appimage_paths,
        flatpak_bundle_paths,
        user_install,
        delete_source,
    ):
        def start_install():
            if deb_paths:
                self.start_deb_install_review(
                    deb_paths,
                    flatpakref_paths,
                    appimage_paths,
                    flatpak_bundle_paths,
                    user_install,
                    delete_source,
                )
            else:
                self.start_install_files_batch(
                    deb_paths,
                    flatpakref_paths,
                    appimage_paths,
                    flatpak_bundle_paths,
                    user_install,
                    delete_source,
                )

        if flatpak_bundle_paths:
            # Bundles go first in the chain: they carry their own consent
            # step, and the continuation below still runs the deb review /
            # batch for everything else in the same flow.
            names = "\n".join(
                f"  {Path(path).name}" for path in flatpak_bundle_paths
            )
            warning = (
                "Flatpak bundles are offline installers: each file carries "
                "the application and its sandbox and installs without "
                "contacting a remote. Only install bundles from publishers "
                f"you trust.\n\nFiles:\n{names}"
            )
            if delete_source:
                warning += (
                    "\n\nAfter successful installation, selected source files "
                    "will be moved to Trash (not permanently deleted); the "
                    "installed Flatpaks remain."
                )
            self.window._show_confirm_dialog(
                "Review Flatpak bundle installation",
                warning,
                "Continue",
                start_install,
            )
            return

        if flatpakref_paths:
            from ...managers.flatpak import FlatpakRefReview

            try:
                review = FlatpakRefReview(flatpakref_paths)
            except ValueError as error:
                self.window.show_message(
                    "Flatpak references cannot be installed",
                    str(error),
                    Gtk.MessageType.ERROR,
                )
                return

            review_texts = review.texts
            reviewed_fields = review.fields_by_path
            self._flatpakref_review = review
            self._flatpakref_staged = review.entries
            self._flatpakref_reviewed_fields = reviewed_fields
            dialog = FlatpakRefReviewDialog(
                self.window,
                review_texts,
                on_install=start_install,
            )
            dialog.present(self.window)
            return

        if not appimage_paths:
            start_install()
            return

        warning = (
            "AppImages are executable programs and are not sandboxed by Appector. "
            "Only install files from publishers you trust. The app will copy each "
            "AppImage into your user applications folder and create a launcher; it "
            "will not run the AppImage during installation. Its name is inferred from "
            "the file name and it will use a generic icon. Some AppImages require "
            "FUSE support to launch."
        )
        if delete_source:
            warning += (
                "\n\nAfter successful installation, selected source files will be "
                "moved to Trash (not permanently deleted); the managed AppImage "
                "copies will remain."
            )
        self.window._show_confirm_dialog(
            "Review AppImage installation",
            warning,
            "Continue",
            start_install,
        )

    def start_deb_install_review(
        self,
        deb_paths,
        flatpakref_paths,
        appimage_paths,
        flatpak_bundle_paths,
        user_install,
        delete_source,
    ):
        """Begin the review→install flow for the given files.

        Returns the flow it started, or ``None`` when another operation
        holds the gate — a caller that registered a completion hook needs
        that answer to know whether its batch will ever run.
        """
        flow = self.window.begin_flow("deb install")
        if flow is None:
            return None
        if self._completion_hook is not None:
            # Bound here: only this batch may fire the registered hook.
            self._hook_flow = flow
        dialog = TaskProgressDialog(
            self.window,
            "Reviewing Debian packages",
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Inspecting package metadata and simulating the APT transaction…"
        )

        run_async(
            lambda: self.deb_install_review_worker(
                flow,
                dialog,
                deb_paths,
                flatpakref_paths,
                appimage_paths,
                flatpak_bundle_paths,
                user_install,
                delete_source,
            ),
            on_error=lambda error: self.window._worker_failed(
                "package review", error
            ),
            name="deb-review",
        )
        return flow

    def deb_install_review_worker(
        self,
        flow,
        dialog,
        deb_paths,
        flatpakref_paths,
        appimage_paths,
        flatpak_bundle_paths,
        user_install,
        delete_source,
    ):
        review, error = review_deb_batch(deb_paths)
        GLib.idle_add(
            self.on_deb_install_review_ready,
            flow,
            dialog,
            review,
            error,
            flatpakref_paths,
            appimage_paths,
            flatpak_bundle_paths,
            user_install,
            delete_source,
        )

    def on_deb_install_review_ready(
        self,
        flow,
        dialog,
        review,
        error,
        flatpakref_paths,
        appimage_paths,
        flatpak_bundle_paths,
        user_install,
        delete_source,
    ):
        # The prepare dialog's job is done; the review dialog takes over
        # the flow, so the gate stays closed (release=False).
        self.window._close_flow_dialog(dialog, "ok", release=False)

        if review is None:
            # Same version already installed: an informational outcome,
            # not a failure. The fast path in review_deb_batch staged
            # nothing, so nothing runs — the user is told, the flow
            # ends cleanly and a pending completion hook learns its
            # batch never began.
            already = isinstance(error, AlreadyInstalledMessage)
            self._abandon_completion_hook(
                "Already installed."
                if already
                else "The package could not be reviewed."
            )
            self.window._finish_flow(flow, "ok" if already else "failed")
            self.window._release_flow(flow)
            self.window.show_message(
                "Already installed"
                if already
                else "Could not review Debian package",
                error,
                Gtk.MessageType.INFO if already else Gtk.MessageType.ERROR,
            )
            return False

        # U10/F13: the structured review dialog shows per-package facts
        # (metadata, maintainer scripts, setuid files, /etc/apt paths,
        # systemd units) instead of a text dump.
        from ..review_dialogs import DebReviewDialog

        review_dialog = DebReviewDialog(
            self.window,
            review,
            on_install=None,  # set below
            delete_source=delete_source,
        )
        on_install, connect_closed = confirm_flow(
            self.window,
            flow,
            on_declined=lambda: (
                self._abandon_completion_hook("Installation declined."),
                review.close(),
            ),
            on_confirmed=lambda: self.start_install_files_batch(
                review.staged_paths,
                flatpakref_paths,
                appimage_paths,
                flatpak_bundle_paths,
                user_install,
                delete_source,
                review,
                flow=flow,
            ),
        )
        review_dialog._on_install = on_install
        connect_closed(review_dialog)
        review_dialog.present(self.window)
        return False

    def install_files_batch_worker(
        self,
        flow,
        dialog,
        deb_paths,
        flatpakref_paths,
        appimage_paths,
        flatpak_bundle_paths,
        user_install,
        delete_source,
        deb_review=None,
    ):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        results = []
        success_count = 0
        total_count = (
            len(deb_paths)
            + len(flatpakref_paths)
            + len(appimage_paths)
            + len(flatpak_bundle_paths)
        )

        if deb_paths:
            if not shutil.which("apt-get"):
                results.append("DEB packages:\nAPT is not available.")
            else:
                success, message = install_deb_batch(
                    deb_paths,
                    output_callback=output_callback,
                    delete_source=delete_source,
                    review=deb_review,
                )
                if success:
                    success_count += len(deb_paths)
                    installed_paths = (
                        deb_review.original_paths
                        if deb_review is not None
                        else deb_paths
                    )
                    installed_names = "\n".join(
                        f"  {Path(path).name}" for path in installed_paths
                    )
                    results.append(f"DEB packages installed:\n{installed_names}")
                    cleanup_lines = [
                        line for line in message.splitlines()
                        if line.startswith("Moved to Trash:")
                        or "Source file kept" in line
                        or "Could not move installation file to Trash" in line
                    ]
                    if cleanup_lines:
                        results.append("\n".join(cleanup_lines))
                else:
                    results.append(f"DEB package installation failed:\n{message}")

        if flatpakref_paths:
            if not shutil.which("flatpak"):
                results.append("Flatpak references:\nFlatpak is not available.")
            else:
                success, message, resolved_count = install_flatpak_ref_batch(
                    flatpakref_paths,
                    user_install,
                    output_callback=output_callback,
                    delete_source=delete_source,
                    # S3: these live on *this controller* (the review was
                    # built in _confirm_appimage_install). Reading them off
                    # the window silently passed None for both, so Flatpak
                    # re-read the original file instead of the staged,
                    # digest-verified copy.
                    reviewed_fields_by_path=self._flatpakref_reviewed_fields,
                    staged_by_path=self._flatpakref_staged,
                )
                if self._flatpakref_review is not None:
                    self._flatpakref_review.close()
                    self._flatpakref_review = None
                    self._flatpakref_staged = None
                    self._flatpakref_reviewed_fields = None
                results.append(f"Flatpak references:\n{message}")
                success_count += resolved_count

        if flatpak_bundle_paths:
            if not shutil.which("flatpak"):
                results.append("Flatpak bundles:\nFlatpak is not available.")
            else:
                success, message, resolved_count = install_flatpak_bundle_batch(
                    flatpak_bundle_paths,
                    user_install,
                    output_callback=output_callback,
                    delete_source=delete_source,
                )
                results.append(f"Flatpak bundles:\n{message}")
                success_count += resolved_count

        if appimage_paths:
            success, message, resolved_count = install_appimage_batch(
                appimage_paths,
                output_callback=output_callback,
                delete_source=delete_source,
            )
            results.append(f"AppImages:\n{message}")
            success_count += resolved_count

        success = success_count == total_count
        if deb_review is not None:
            deb_review.close()
        GLib.idle_add(
            self.on_install_files_batch_finished,
            flow,
            dialog,
            success,
            "\n\n".join(results),
        )

    def on_install_files_batch_finished(self, flow, dialog, success, message):
        # One-shot and flow-bound: whoever registered the hook gets
        # exactly this batch's outcome, and no later install can inherit
        # it — a hook registered for another (or no) batch is left alone.
        hook = None
        if self._completion_hook is not None and self._hook_flow == flow:
            hook, self._completion_hook = self._completion_hook, None
            self._hook_flow = None
        if hook is not None:
            try:
                hook(success, message)
            except Exception as error:  # a hook must never break the report
                _log_action(
                    f"INSTALL_HOOK_FAILED error={type(error).__name__}: {error}"
                )
        self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:
            self.window.reload()

            if success:
                # Finish first: close() is refused while the dialog still
                # blocks closing, so a bare close() would leave the dialog
                # on screen for good (and hold the gate with it).
                self.window._close_flow_dialog(dialog, "ok", "Installation finished.", flow=flow)
                self.window.show_message(
                    "Installation finished",
                    message,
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
    # Flatpakref browsing (file chooser → installer dialog paths)
    # ------------------------------------------------------------

    def on_flatpakref_browse_clicked(self, button, dialog):
        if hasattr(Gtk, "FileDialog"):
            file_dialog = Gtk.FileDialog.new()
            file_dialog.set_title("Select installation files")

            installer_filter = Gtk.FileFilter()
            installer_filter.set_name(
                "Installable files (*.deb, *.flatpakref, *.flatpak, *.AppImage)"
            )
            installer_filter.add_pattern("*.deb")
            installer_filter.add_pattern("*.flatpakref")
            installer_filter.add_pattern("*.flatpak")
            installer_filter.add_pattern("*.AppImage")
            installer_filter.add_pattern("*.appimage")

            all_filter = Gtk.FileFilter()
            all_filter.set_name("All files")
            all_filter.add_pattern("*")

            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(installer_filter)
            filters.append(all_filter)

            file_dialog.set_filters(filters)

            if hasattr(file_dialog, "open_multiple"):
                def callback(fd, result):
                    try:
                        files_model = fd.open_multiple_finish(result)
                    except GLib.Error as error:
                        # U6: cancelling the file chooser is not an error.
                        if error.domain == "gtk-dialog-error-quark" and error.code in (
                            0,
                            1,
                        ):
                            return
                        return
                    except Exception:
                        return

                    paths = []

                    if files_model:
                        for i in range(files_model.get_n_items()):
                            file = files_model.get_item(i)

                            if file:
                                path = file.get_path()

                                if path:
                                    paths.append(path)

                    if paths:
                        self.window.install_dialog._set_installer_dialog_paths(dialog, paths)
                        dialog.mode_ref_button.set_active(True)

                dialog._file_dialog_callback = callback
                file_dialog.open_multiple(self.window, None, callback)
                return

        # Fallback for older GTK file chooser
        chooser = Gtk.FileChooserDialog(
            transient_for=self.window,
            modal=True,
            action=Gtk.FileChooserAction.OPEN,
        )

        chooser.set_property("title", "Select installation files")
        chooser.set_select_multiple(True)

        chooser.add_button("Cancel", Gtk.ResponseType.CANCEL)
        chooser.add_button("Open", Gtk.ResponseType.OK)

        installer_filter = Gtk.FileFilter()
        installer_filter.set_name(
            "Installable files (*.deb, *.flatpakref, *.flatpak, *.AppImage)"
        )
        installer_filter.add_pattern("*.deb")
        installer_filter.add_pattern("*.flatpakref")
        installer_filter.add_pattern("*.flatpak")
        installer_filter.add_pattern("*.AppImage")
        installer_filter.add_pattern("*.appimage")

        chooser.add_filter(installer_filter)

        chooser.connect(
            "response",
            self.on_flatpakref_chooser_response,
            dialog,
        )

        chooser.present()

    def on_flatpakref_chooser_response(self, chooser, response, dialog):
        if response == Gtk.ResponseType.OK:
            files = chooser.get_files()
            paths = []

            if files:
                for i in range(files.get_n_items()):
                    file = files.get_item(i)

                    if file:
                        path = file.get_path()

                        if path:
                            paths.append(path)

            if paths:
                self.window.install_dialog._set_installer_dialog_paths(dialog, paths)
                dialog.mode_ref_button.set_active(True)

        chooser.destroy()


    # ------------------------------------------------------------
    # Flatpak app-id batch installation (from the install dialog)
    # ------------------------------------------------------------

    def start_flatpak_app_id_batch_install(self, app_ids, user_install):
        flow = self.window.begin_flow("Flatpak installation")
        if flow is None:
            return
        # Consent: the user picked these apps in the install dialog.
        flow.ask_confirmation()
        flow.start_running()
        dialog = TaskProgressDialog(
            self.window,
            "Installing Flatpak apps",
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(
            f"Installing {len(app_ids)} Flatpak app(s)…"
        )

        run_async(
            lambda: self.flatpak_app_id_batch_install_worker(
                flow, dialog, app_ids, user_install
            ),
            on_error=lambda error: self.window._worker_failed(
                "Flatpak installation", error
            ),
            name="flatpak-batch",
        )

    def flatpak_app_id_batch_install_worker(
        self, flow, dialog, app_ids, user_install
    ):
        def output_callback(line):
            if dialog is not None:
                GLib.idle_add(
                    dialog.append_output,
                    line,
                )

        success, message, success_count = install_flatpak_app_id_batch(
            app_ids,
            user_install,
            output_callback=output_callback,
        )
        GLib.idle_add(
            self.on_flatpak_app_id_batch_install_finished,
            flow,
            dialog,
            success,
            message,
            success_count,
        )

    def on_flatpak_app_id_batch_install_finished(
        self, flow, dialog, success, message, _success_count
    ):
        self.window._finish_flow(flow, "ok" if success else "failed")
        if dialog is not None:
            self.window.reload()

            if success:
                # Finish first: close() is refused while the dialog still
                # blocks closing, so a bare close() would leave the dialog
                # on screen for good (and hold the gate with it).
                self.window._close_flow_dialog(dialog, "ok", "Installation finished.", flow=flow)
                self.window.show_message(
                    "Installation finished",
                    message,
                    Gtk.MessageType.INFO,
                )
            else:
                dialog.finish_failure(message)
                # Kept open for review; the "closed" handler releases the
                # gate.
        else:
            self.window._release_flow(flow)

        return False
