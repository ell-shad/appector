"""The update-check and update-installation workflows (A-01 extraction).

The window used to spread these workflows over six methods: the update
check (progress dialog → structured APT/Flatpak/Snap report → the
results dialog with its per-item selection), the execution of the
selected updates with its cancel token, and the outcome reporting. It
lives here now (R2 of the Phase 5 plan) and reaches the window only
through ``self.window`` for the shared services: the flow gate,
dialogs, reload.

The window keeps ``on_check_updates_clicked`` as a one-line delegate so
the ``check-updates`` window action and its signature test keep one
stable entry point.
"""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from ...actions import (
    _format_size,
    _refresh_apt_lists,
    check_available_updates,
    execute_available_updates,
)
from ... import changelog, settings
from ...updater import (
    UpdateCancelled,
    UpdateError,
    check_for_update,
    detect_apt_self_update,
    discard_download,
    download_release_update,
    verify_release_update,
)
from ... import __version__
from ..changelog_dialog import show_changelog
from ..progress_dialog import TaskProgressDialog
from ..tasks import CancelToken, run_async


class UpdatesController:
    """The update workflows, owned end to end."""

    def __init__(self, window):
        self.window = window
        # The running update installation's cancel token: a fresh one is
        # created each time the user confirms the results dialog.
        self._updates_cancel = None
        # The self-update (5.2) install in progress: its finish reports
        # differently from a regular installed-apps update.
        self._self_update_install = False
        self._self_update_version = None
        # Which offer the banner currently carries: "apt" routes a click
        # through the signed repository's helper action, "github" through
        # the 5.3 download. APT is the default so a click on a banner
        # that was never shown can only reach the local preflight.
        self._self_update_source = "apt"

    # -- background check presentation (phase 2) ------------------------

    def show_updates_banner(self, count, sources=()):
        """Surface a background check's result without hijacking the UI.

        The banner is informational only: Review re-runs the interactive
        check, so the report the user acts on is always fresh and always
        consented to (R1 §7.3 step 3). ``sources`` is the structured
        per-source list from the report; it only names the managers in
        the title.
        """
        banner = getattr(self.window, "updates_banner", None)
        if banner is None:
            return
        if not count:
            banner.set_revealed(False)
            return
        managers = sorted({
            str(item.get("source", "")).split(" ")[0]
            for item in sources
            if isinstance(item, dict) and item.get("count") and item.get("source")
        })
        suffix = f" ({', '.join(managers)})" if managers else ""
        banner.set_title(
            f"{count} update{'s' if count != 1 else ''} available{suffix}."
        )
        banner.set_button_label("Review")
        banner.set_revealed(True)

    def on_updates_banner_clicked(self, *_args):
        """Review = re-run the interactive check (freshness + consent)."""
        self.on_check_updates_clicked()

    # -- self-update banner (roadmap 5.2) --------------------------------

    def show_self_update_banner(self, info):
        """Offer the newer Appector found by the background self check.

        ``info`` is ``detect_apt_self_update()``'s result (a ``candidate``),
        the GitHub release check's result (a ``version`` + ``url``), or the
        restored settings cache — which carries the same two shapes, so a
        restart re-announces the last offer without a new check.

        Informational until clicked: the APT button re-detects first and
        the GitHub button re-checks the release, so a stale offer can
        never start an install.
        """
        banner = getattr(self.window, "self_update_banner", None)
        if banner is None:
            return
        version = str(
            info.get("candidate") or info.get("version") or ""
        ).strip()
        if not version:
            return
        self._self_update_source = "github" if info.get("url") else "apt"
        if self._self_update_source == "github":
            banner.set_title(
                f"Appector {version} is available — Download & install"
            )
            banner.set_button_label("Download")
        else:
            banner.set_title(f"Appector {version} is available.")
            banner.set_button_label("Update")
        banner.set_revealed(True)

    def hide_self_update_banner(self):
        banner = getattr(self.window, "self_update_banner", None)
        if banner is not None:
            banner.set_revealed(False)

    def on_self_update_banner_clicked(self, *_args):
        """Re-check, then ask for consent; never install from a cache.

        The APT route re-detects (the cached offer may be stale — the
        package could have been upgraded outside Appector since the
        check); the GitHub route re-reads the release metadata and
        downloads it fresh. Neither ever installs from a stored answer.
        """
        if self._self_update_source == "github":
            self.start_self_update_download()
            return
        flow = self.window.begin_flow("Appector update")
        if flow is None:
            return
        run_async(
            detect_apt_self_update,
            on_done=lambda found: self._self_update_preflight(flow, found),
            on_error=lambda error: self._self_update_preflight_failed(
                flow, error
            ),
            name="self-update-preflight",
        )

    def _self_update_preflight_failed(self, flow, error):
        self.window._finish_flow(flow, "failed")
        self.window._release_flow(flow)
        self.window.show_message(
            "Could not check for updates",
            str(error),
            Gtk.MessageType.ERROR,
        )
        return GLib.SOURCE_REMOVE

    def _self_update_preflight(self, flow, found):
        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)
        if not (isinstance(found, dict) and found.get("available")):
            # Stale cache: nothing newer from the signed repo right now.
            self._clear_self_update_offer()
            if isinstance(found, dict):
                self.window.show_toast("Appector is up to date.")
            return GLib.SOURCE_REMOVE
        dialog = Adw.AlertDialog.new(
            f"Update Appector to {found['candidate']}?",
            (
                f"Installed version: {found['installed']}\n"
                f"Available version: {found['candidate']}\n\n"
                "The upgrade runs through your configured APT repository "
                "and asks for your administrator password (polkit). "
                "Nothing is installed without your confirmation."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("update", "Update")
        dialog.set_response_appearance(
            "update", Adw.ResponseAppearance.SUGGESTED
        )
        # The safe answer owns the keyboard default: a reflexive Enter
        # must not start a system change, only a deliberate click may.
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_self_update_confirm, found)
        dialog.present(self.window)
        return GLib.SOURCE_REMOVE

    def _on_self_update_confirm(self, _dialog, response, found):
        if response != "update":
            return
        # The existing installed-apps flow is the whole privileged
        # surface: Plan(apt-upgrade) → helper → root-side re-simulation
        # → polkit's auth_admin_keep (roadmap 5.2, R4 §5.2).
        self._self_update_install = True
        self._self_update_version = str(found["candidate"])
        self.start_available_updates(
            [
                {
                    "manager": "APT",
                    "scope": None,
                    "id": "appector",
                    "detail": (
                        f"{found['installed']} → {found['candidate']}"
                    ),
                }
            ]
        )

    # -- the release download (roadmap 5.3) ------------------------------

    def start_self_update_download(self, *_args):
        """Re-check the release, download it and verify it (no install yet).

        The download runs in a worker thread behind a cancellable
        progress dialog; the files are only handed on to the package
        review once :func:`verify_release_update` has passed, and the
        install itself is a separate, explicit consent.
        """
        flow = self.window.begin_flow("Appector update download")
        if flow is None:
            return
        token = CancelToken()
        dialog = TaskProgressDialog(
            self.window,
            "Downloading the Appector update",
            cancel_token=token,
            flow=flow,
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status("Checking for the latest release…")
        run_async(
            lambda: self._self_update_download_worker(dialog, token),
            on_done=lambda result: self._on_self_update_download_done(
                flow, dialog, result
            ),
            on_error=lambda error: self._on_self_update_download_error(
                flow, dialog, error
            ),
            name="self-update-download",
        )

    def _report_download_progress(self, dialog, done, total, name):
        dialog.set_status(f"Downloading {name}…")
        if isinstance(total, int) and total > 0:
            dialog.set_fraction(done, total)
        return False

    def _self_update_download_worker(self, dialog, token):
        """Fresh metadata → download → verify, entirely off the main loop."""
        try:
            release = check_for_update(__version__)
        except (RuntimeError, ValueError, OSError) as error:
            return {"error": str(error)}
        if release.get("not_modified") or not release.get("available"):
            return {"up_to_date": True}

        def progress(done, total, name):
            GLib.idle_add(
                self._report_download_progress, dialog, done, total, name
            )

        download = None
        try:
            download = download_release_update(
                release["assets"],
                release["version"],
                tag=release.get("tag"),
                cancel=lambda: token.cancelled,
                progress=progress,
            )
            # Verification discards the files on any mismatch, so a
            # failed check never leaves a suspect package in the cache.
            verified = verify_release_update(download, release["version"])
        except UpdateCancelled:
            discard_download(download)
            return {"cancelled": True}
        except UpdateError as error:
            discard_download(download)
            return {"error": str(error)}
        return {
            "download": download,
            "verified": verified,
            "release": {
                "version": release["version"],
                "url": release.get("url", ""),
                "notes": release.get("notes", ""),
            },
        }

    def _on_self_update_download_done(self, flow, dialog, result):
        if not isinstance(result, dict):
            result = {"error": f"unexpected download result: {result!r}"}
        if result.get("cancelled"):
            outcome = "cancelled"
        elif result.get("error") or result.get("up_to_date"):
            outcome = "failed"
        else:
            outcome = "ok"
        # Terminal first: the gate may only open from a finished flow.
        self.window._finish_flow(flow, outcome)
        # Released here rather than on the dialog's close: the consent
        # dialog below must never meet a gate that is still closing (the
        # later "closed" handler's release is a no-op — the flow is gone).
        self.window._release_flow(flow)
        if result.get("cancelled"):
            dialog.finish_cancelled("Download cancelled.")
            dialog.close()
            return False
        if result.get("up_to_date"):
            dialog.finish_results("Appector is up to date.")
            dialog.close()
            self.window.show_toast("Appector is up to date.")
            return False
        if result.get("error"):
            dialog.finish_failure(result["error"])
            dialog.close()
            self.window.show_message(
                "Could not download the update",
                str(result["error"]),
                Gtk.MessageType.ERROR,
            )
            return False
        dialog.finish_results("Downloaded and verified.")
        dialog.close()
        self._offer_self_update_install(result)
        return False

    def _on_self_update_download_error(self, flow, dialog, error):
        # Only an unexpected crash lands here; every expected failure is
        # reported by the worker itself with its own user-facing text.
        self.window._finish_flow(flow, "failed")
        self.window._release_flow(flow)
        dialog.finish_failure(error)
        dialog.close()
        self.window.show_message(
            "Could not download the update",
            str(error),
            Gtk.MessageType.ERROR,
        )
        return False

    def _offer_self_update_install(self, result):
        """Present what was downloaded, then ask before installing it.

        Roadmap step 4: release notes, size, digest and install source
        are all on screen before the button that leads to a system change
        exists — and the install still goes through the ordinary package
        review, so nothing here is a shortcut around it.
        """
        download = result["download"]
        verified = result["verified"]
        release = result["release"]
        version = str(release["version"])
        name = Path(download["deb"]).name
        lines = [
            f"Installed version: {__version__}",
            f"Available version: {version}",
            f"Package: {name} "
            f"({_format_size(download.get('size') or 0)})",
            f"SHA-256: {verified['sha256']}",
            f"Source: {release['url']}",
        ]
        excerpt = str(release.get("notes") or "").strip()
        if excerpt:
            lines.append(f"\nRelease notes:\n{excerpt}")
        notes = [str(note) for note in verified.get("notes") or []]
        if notes:
            lines.append("\n" + "\n".join(notes))
        lines.append(
            "\nInstall it now? Appector reviews the package and asks for "
            "your administrator password (polkit). Nothing is installed "
            "without your confirmation."
        )
        dialog = Adw.AlertDialog.new(
            f"Install Appector {version}?", "\n".join(lines)
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("install", "Install")
        dialog.set_response_appearance(
            "install", Adw.ResponseAppearance.SUGGESTED
        )
        # The safe answer owns the keyboard default: a reflexive Enter
        # must not start a system change, only a deliberate click may.
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_release_update_confirm, result)
        dialog.present(self.window)

    def _on_release_update_confirm(self, _dialog, response, result):
        if response != "install":
            # Declining keeps the verified download in the cache: it can
            # only ever be installed through this consent, and it saves a
            # re-download if the user changes their mind.
            return
        download = result["download"]
        self._self_update_install = True
        self._self_update_version = str(result["release"]["version"])
        install_files = self.window.install_files
        install_files.set_completion_hook(
            self._on_self_update_install_finished
        )
        started = install_files.start_deb_install_review(
            [str(download["deb"])], [], [], [], False, False
        )
        if started is None:
            # The gate was busy: no install began, so no completion is
            # coming and no restart toast may ever fire for it.
            install_files.set_completion_hook(None)
            self._self_update_install = False
            self._self_update_version = None
            self.window.show_toast(
                "Another operation is running — try the update again."
            )

    def _on_self_update_install_finished(self, success, _message):
        """One-shot completion hook from the deb install path (5.3 step 6)."""
        version = self._self_update_version
        self._self_update_install = False
        self._self_update_version = None
        if success and version:
            self._report_self_update_installed(version)

    def _report_self_update_installed(self, version):
        """Clear the offer and say how the new version is picked up.

        The running process keeps the old code until it is restarted —
        there is no portable Gio restart (R1) — so the toast says so
        instead of pretending the update already took effect.
        """
        self._clear_self_update_offer()
        self.window.show_toast(
            f"Appector updated to {version} — restart to use the "
            "new version."
        )

    def _clear_self_update_offer(self):
        """Drop a stale offer: nothing newer is on offer right now.

        The banner and the settings cache travel together — a cached
        offer restored on the next launch must not outlive the check
        that just disproved it.
        """
        self.hide_self_update_banner()
        if settings.current()["available_self_update"] is not None:
            settings.update(available_self_update=None)

    def on_refresh_package_sources(self, button=None):
        """Refresh the APT package lists as its own action (R4 §5.1 step 7).

        Separate from the check on purpose: this is the one privileged,
        explicitly consented step — the polkit prompt names ``apt-update``
        — while the check itself never asks for root.
        """
        flow = self.window.begin_flow("package list refresh")
        if flow is None:
            return
        dialog = TaskProgressDialog(self.window, "Refreshing package sources")
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status("Refreshing the APT package lists…")
        run_async(
            lambda: self._refresh_sources_worker(flow, dialog),
            on_error=lambda error: self.window._worker_failed(
                "package list refresh", error
            ),
            name="refresh-package-sources",
        )

    def _refresh_sources_worker(self, flow, dialog):
        refreshed, note = _refresh_apt_lists()
        GLib.idle_add(
            self._refresh_sources_finished, flow, dialog, refreshed, note
        )

    def _refresh_sources_finished(self, flow, dialog, refreshed, note):
        self.window._finish_flow(flow, "ok" if refreshed else "failed")
        self.window._close_flow_dialog(
            dialog, "ok" if refreshed else "failed", flow=flow
        )
        self.window._release_flow(flow)
        if refreshed:
            self.window.show_toast("Package sources refreshed.")
        else:
            self.window.show_message(
                "Package sources not refreshed",
                note
                or (
                    "The APT package lists could not be refreshed. "
                    "Check your network connection and try again."
                ),
                Gtk.MessageType.WARNING,
            )
        return GLib.SOURCE_REMOVE


    # -- the results dialog (N-12: the changelog door) ---------------

    def _append_update_row(self, results_box, item, selections):
        """One consent row: its checkbox plus its changelog door.

        APT and Flatpak updates open the changelog pane (N-12) so the
        press that follows is a decision, not a hope; Snap has no
        changelog to offer, so its row stays exactly the checkbox it
        was — a door to nothing would only disappoint.
        """
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        check = Gtk.CheckButton()
        check.set_active(True)
        label = Gtk.Label(
            label=item["id"]
            + (f"   {item['detail']}" if item.get("detail") else ""),
        )
        label.set_xalign(0)
        label.set_wrap(True)
        label.set_selectable(True)
        check.set_child(label)
        check.set_hexpand(True)
        box.append(check)

        if changelog.supports(item.get("manager")):
            button = Gtk.Button(label="Changelog")
            button.add_css_class("flat")
            button.set_tooltip_text(
                "Read what this update changes before installing it"
            )
            button.connect(
                "clicked", self._on_row_changelog_clicked, item
            )
            box.append(button)

        results_box.append(box)
        selections.append((check, item))

    @staticmethod
    def _on_row_changelog_clicked(button, item):
        # The pane anchors to the button's own window — the results
        # dialog — so it opens over the decision it informs. The check
        # read the exact ref off remote-ls; it travels so the pane
        # never has to guess a branch.
        show_changelog(
            button,
            item.get("manager"),
            item.get("id"),
            item.get("scope"),
            item.get("remote"),
            item.get("ref"),
        )

    def on_check_updates_clicked(self, button=None):
        flow = self.window.begin_flow("update check")
        if flow is None:
            return
        dialog = TaskProgressDialog(
            self.window,
            "Checking for installed app updates",
        )
        self.window.coordinator.attach_dialog(dialog)
        dialog.present(self.window)
        dialog.set_status(
            "Checking available APT, Flatpak, and Snap package updates…"
        )
        run_async(
            lambda: self.check_updates_worker(flow, dialog),
            on_error=lambda error: self.window._worker_failed("update check", error),
            name="check-updates",
        )

    def check_updates_worker(self, flow, dialog):
        success, message = check_available_updates()
        GLib.idle_add(
            self.on_check_updates_finished, flow, dialog, success, message
        )

    def on_check_updates_finished(self, flow, dialog, success, message):
        # ``message`` is the result dict (the details view gets it from
        # the caller); the progress dialog only needs the outcome.
        self.window._finish_flow(flow, "ok" if success else "failed")
        self.window._close_flow_dialog(dialog, "ok" if success else "failed", flow=flow)
        self.window._release_flow(flow)
        # Phase 2: an interactive check is a fresh check too — the count,
        # the status model and the background banner follow the report the
        # user is about to read (no toast: the dialog already says it).
        self.window.auto_updates.apply_report(success, message)
        update_items = message.get("updates", [])
        dialog = Gtk.Dialog(
            transient_for=self.window,
            modal=True,
            title="Available updates" if update_items else (
                "Update check results" if success else "Update check failed"
            ),
            default_width=700,
            default_height=620,
        )
        dialog.set_resizable(True)

        content = dialog.get_content_area()
        content.set_spacing(12)
        content.set_margin_top(12)
        content.set_margin_bottom(12)
        content.set_margin_start(12)
        content.set_margin_end(12)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_min_content_width(540)
        scrolled.set_min_content_height(440)
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
        )
        results_box.set_margin_top(8)
        results_box.set_margin_bottom(8)
        results_box.set_margin_start(8)
        results_box.set_margin_end(8)
        scrolled.set_child(results_box)

        manager_names = {
            "APT": "APT",
            "Flatpak": "Flatpak",
            "Snap": "Snap",
        }
        selections = []
        groups = {}
        for item in update_items:
            key = (item["manager"], item.get("scope"))
            groups.setdefault(key, []).append(item)

        for manager, count in message.get("checks", []):
            header = Gtk.Label(
                label=f"{manager}  ·  {count} update{'s' if count != 1 else ''}",
            )
            header.set_xalign(0)
            header.add_css_class("heading")
            results_box.append(header)

            # One key per check: APT/Snap are (manager, None), a scoped
            # Flatpak check is ("Flatpak", scope). (This used to build
            # ("Flatpak", …) for every manager, so APT and Snap fell
            # through to the leftover loop and rendered a second,
            # empty heading above their real rows.)
            if manager.startswith("Flatpak ("):
                key = (
                    "Flatpak",
                    manager.removeprefix("Flatpak (").removesuffix(")"),
                )
            else:
                key = (manager, None)
            for item in groups.pop(key, []):
                self._append_update_row(results_box, item, selections)

            if count == 0:
                empty = Gtk.Label(label="No updates available.")
                empty.set_xalign(0)
                empty.add_css_class("dim-label")
                results_box.append(empty)

        for (manager, scope), items in groups.items():
            label = manager_names.get(manager, manager)
            if scope:
                label += f" ({scope})"
            heading = Gtk.Label(
                label=f"{label}  ·  {len(items)} update{'s' if len(items) != 1 else ''}",
            )
            heading.set_xalign(0)
            heading.add_css_class("heading")
            results_box.append(heading)
            for item in items:
                self._append_update_row(results_box, item, selections)

        for error in message.get("errors", []):
            error_label = Gtk.Label(label=error)
            error_label.set_xalign(0)
            error_label.set_wrap(True)
            error_label.add_css_class("error")
            results_box.append(error_label)

        # Phase 2 (R4 §5.1 step 8): say what the check does *not* cover.
        # AppImage and manually installed apps have no package-manager
        # update channel, so silence from them must not read as "current".
        notes = message.setdefault("notes", [])
        honesty = (
            "AppImage and manually installed apps are not covered by "
            "this check; update them from their own source."
        )
        if honesty not in notes:
            notes.append(honesty)

        for note in message.get("notes", []):
            note_label = Gtk.Label(label=note)
            note_label.set_xalign(0)
            note_label.set_wrap(True)
            note_label.add_css_class("dim-label")
            results_box.append(note_label)

        # N-3: every row starts checked, so the first press is already
        # an update-all — the label says so — and the select toggles
        # make one-click "all" reachable again after a partial pass.
        selection_toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        select_all = Gtk.Button(label="Select all")
        select_none = Gtk.Button(label="Select none")
        selection_toolbar.append(select_all)
        selection_toolbar.append(select_none)
        content.append(selection_toolbar)
        content.append(scrolled)

        update_button = dialog.add_button(
            "Update selected",
            Gtk.ResponseType.APPLY,
        )
        update_button.set_sensitive(bool(selections))
        close_button = dialog.add_button("Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_widget(update_button if selections else close_button)

        def update_selection_state(*_args):
            selected_count = sum(button.get_active() for button, _item in selections)
            if selections and selected_count == len(selections):
                update_button.set_label(f"Update all ({selected_count})")
            else:
                update_button.set_label(f"Update selected ({selected_count})")
            update_button.set_sensitive(selected_count > 0)

        def set_all(active):
            for check_button, _item in selections:
                check_button.set_active(active)

        select_all.connect("clicked", lambda *_args: set_all(True))
        select_none.connect("clicked", lambda *_args: set_all(False))

        for check_button, _item in selections:
            check_button.connect("toggled", update_selection_state)
        update_selection_state()

        def on_update_results_response(current_dialog, response):
            if response == Gtk.ResponseType.APPLY:
                selected = [
                    item for check_button, item in selections
                    if check_button.get_active()
                ]
                current_dialog.destroy()
                self.start_available_updates(selected)
            else:
                current_dialog.destroy()

        dialog.connect("response", on_update_results_response)
        dialog.present()
        return False

    def start_available_updates(self, updates):
        flow = self.window.begin_flow("update installation")
        if flow is None:
            return
        # The results dialog was the consent step: the user pressed
        # "Update selected", so the machine walks through it at once.
        flow.ask_confirmation()
        flow.start_running()
        self._updates_cancel = CancelToken()
        dialog = TaskProgressDialog(
            self.window,
            "Updating apps",
            cancel_token=self._updates_cancel,
            flow=flow,
        )
        self.window.coordinator.attach_dialog(dialog)
        # The results stay on screen for review: the gate releases when
        # the user closes the dialog.
        dialog.connect("closed", lambda *_args: self.window._release_flow(flow))
        dialog.present(self.window)
        dialog.set_status(
            f"Installing {len(updates)} selected update(s)…"
        )
        run_async(
            lambda: self.available_updates_worker(flow, dialog, updates),
            on_error=lambda error: self.window._worker_failed("update installation", error),
            name="install-updates",
        )

    def available_updates_worker(self, flow, dialog, updates):
        def output_callback(line):
            if dialog:
                GLib.idle_add(dialog.append_output, line)

        success, message = execute_available_updates(
            updates,
            output_callback=output_callback,
            cancel=self._updates_cancel.event,
        )
        GLib.idle_add(
            self.on_available_updates_finished,
            flow,
            dialog,
            success,
            message,
            self._updates_cancel.cancelled and not success,
        )

    def on_available_updates_finished(
        self, flow, dialog, success, message, cancelled=False
    ):
        if cancelled:
            self.window._finish_flow(flow, "cancelled")
        else:
            self.window._finish_flow(flow, "ok" if success else "failed")
        if self._self_update_install:
            # Roadmap 5.3 step 6, applied to the APT route: report the
            # outcome, clear the offer, and say how the new version is
            # picked up.
            self._self_update_install = False
            version = self._self_update_version
            self._self_update_version = None
            if success and version:
                self._report_self_update_installed(version)
        if dialog:
            if cancelled:
                dialog.finish_cancelled(message)
            elif success:
                dialog.finish_results(message)
            else:
                dialog.finish_failure(message)
            # Kept open for review; the "closed" handler releases the gate.
        else:
            self.window._release_flow(flow)
        self.window.reload()
        return False

    def on_check_appector_updates(self):
        # CONCUR-1: the check is a flow like any other; the button goes
        # dark through the coordinator observer, not by hand here.
        flow = self.window.begin_flow("appector update check")
        if flow is None:
            return
        self.window.show_toast("Checking for Appector updates…")
        run_async(
            lambda: self._check_appector_updates_worker(flow),
            on_error=lambda error: self.window._worker_failed(
                "Appector update check", error
            ),
            name="appector-update-check",
        )

    def _check_appector_updates_worker(self, flow):
        # Roadmap 5.2: the signed APT repository is the preferred
        # answer — it is local, and apt's own GPG verification is the
        # trust anchor. The GitHub release page stays the fallback for
        # installs the repository does not cover.
        found = detect_apt_self_update()
        if found is not None:
            GLib.idle_add(self._show_apt_self_update_result, flow, found)
            return
        try:
            result = check_for_update(__version__)
            GLib.idle_add(self._show_appector_update_result, flow, result, None)
        except (RuntimeError, ValueError, OSError) as error:
            GLib.idle_add(
                self._show_appector_update_result, flow, None, str(error)
            )

    def _show_apt_self_update_result(self, flow, found):
        # Terminal first: the gate may only open from a finished flow.
        self.window._finish_flow(flow, "ok")
        self.window._release_flow(flow)
        if not found.get("available"):
            # The repository's answer disproves the cached offer.
            self._clear_self_update_offer()
            self.window.show_toast(
                "Appector is up to date in the configured APT repository."
            )
            return GLib.SOURCE_REMOVE
        # The same cache and banner the background check uses, and an
        # install offer here: this dialog is the consent step.
        settings.update(
            available_self_update={"version": str(found["candidate"])}
        )
        self.show_self_update_banner(found)
        dialog = Adw.AlertDialog.new(
            f"Appector {found['candidate']} is available",
            (
                f"Installed version: {found['installed']}\n"
                f"Available version: {found['candidate']}\n\n"
                "Install the upgrade through your configured APT "
                "repository? It asks for your administrator password "
                "(polkit) and installs nothing without it."
            ),
        )
        dialog.add_response("close", "Close")
        dialog.add_response("update", "Update")
        dialog.set_response_appearance(
            "update", Adw.ResponseAppearance.SUGGESTED
        )
        dialog.set_default_response("close")
        dialog.set_close_response("close")
        dialog.connect("response", self._on_self_update_confirm, found)
        dialog.present(self.window)
        return GLib.SOURCE_REMOVE

    def _show_appector_update_result(self, flow, result, error):
        # Terminal first: the gate may only open from a finished flow.
        self.window._finish_flow(flow, "failed" if error else "ok")
        self.window._release_flow(flow)
        if error:
            self.window.show_message(
                "Could not check for updates",
                error,
                Gtk.MessageType.ERROR,
            )
        elif result["available"]:
            version = result["version"]
            # Same cache and banner the background check uses: the offer
            # survives a restart, and the banner names the route (5.3).
            cache = {"version": version, "url": result["url"]}
            settings.update(available_self_update=cache)
            if result.get("etag"):
                settings.update(self_update_etag=str(result["etag"]))
            self.show_self_update_banner(result)
            # G-09: an Adw alert instead of the mixed Gtk.MessageDialog.
            dialog = Adw.AlertDialog.new(
                f"Appector {version} is available",
                (
                    f"Installed version: {__version__}\n"
                    f"Available version: {version}\n\n"
                    "Download it now and let Appector verify the package "
                    "against the release's checksums before asking you to "
                    "install it — or open the release page to fetch "
                    f"appector_{version}_all.deb and SHA256SUMS yourself."
                ),
            )
            dialog.add_response("close", "Close")
            dialog.add_response("open", "Release Page")
            dialog.add_response("download", "Download")
            dialog.set_response_appearance(
                "download", Adw.ResponseAppearance.SUGGESTED
            )
            dialog.set_default_response("close")
            dialog.set_close_response("close")
            dialog.connect(
                "response", self._on_appector_update_dialog_response, result["url"]
            )
            dialog.present(self.window)
        else:
            self._clear_self_update_offer()
            self.window.show_toast("Appector is up to date.")
        return GLib.SOURCE_REMOVE

    def _on_appector_update_dialog_response(self, dialog, response, release_url):
        # Adw closes the alert itself when a response is chosen.
        if response == "download":
            self.start_self_update_download()
            return
        if response != "open":
            return

        try:
            Gio.AppInfo.launch_default_for_uri(release_url, None)
        except GLib.Error as error:
            self.window.show_message(
                "Could not open release page",
                str(error),
                Gtk.MessageType.ERROR,
            )
