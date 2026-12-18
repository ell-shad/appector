from gi.repository import GObject

from .models import AppEntry


class AppItem(GObject.Object):
    __gtype_name__ = "AppItem"

    name = GObject.Property(type=str, default="")
    manager = GObject.Property(type=str, default="")
    source = GObject.Property(type=str, default="")
    version = GObject.Property(type=str, default="")
    installed_at = GObject.Property(type=str, default="")
    category = GObject.Property(type=str, default="")
    details = GObject.Property(type=str, default="")
    package_id = GObject.Property(type=str, default="")

    marked = GObject.Property(type=bool, default=False)
    marked_label = GObject.Property(type=str, default="")

    # Phase 2 (R2 step 5): the last background/interactive update check
    # found an update for this (manager, package_id). A GObject property
    # — not a plain attribute — so the row badges re-render the moment
    # the id set changes, without rebinding the whole list.
    has_update = GObject.Property(type=bool, default=False)

    icon = GObject.Property(type=str, default="")
    is_gui_app = GObject.Property(type=bool, default=True)
    exec_name = GObject.Property(type=str, default="")
    is_duplicate = GObject.Property(type=bool, default=False)
    removal_paths = GObject.Property(type=str, default="")
    installation = GObject.Property(type=str, default="")

    def __init__(self, app: AppEntry):
        super().__init__()

        self.marked = False
        self.marked_label = ""

        self.update_from(app)

    def update_from(self, app: AppEntry):
        """(Re)apply one entry's scanned fields (A-04).

        The diff-by-key store rebuild reuses the AppItem whose key is
        still present and refreshes it here, so a rescan does not churn
        GObjects. The mark flags are deliberately *not* set: they come
        from the persisted marks, not from the scan, and are applied by
        the rebuild itself.
        """
        self.name = app.name
        self.manager = app.manager
        self.source = app.source
        self.package_id = app.package_id
        self.version = app.version or ""
        self.installed_at = app.installed_at or ""
        self.category = app.category or "Other"
        self.details = app.details or ""
        self.icon = app.icon or ""
        self.is_gui_app = getattr(app, "is_gui_app", True)
        self.exec_name = getattr(app, "exec_name", "") or ""
        self.is_duplicate = getattr(app, "is_duplicate", False)
        self.removal_paths = "\n".join(getattr(app, "removal_paths", []) or [])
        self.installation = getattr(app, "installation", "") or ""
