"""Project model representing a code / workspace project."""
from __future__ import annotations
from pathlib import Path
from django.db import models
from server.models.base_model import BaseModel
from runtime.observable_keys import root_key, row_key


class Project(BaseModel):
    """A named project with an optional primary workspace folder."""


    name: str = models.CharField(default="", max_length=255, help_text="")
    description: str = models.TextField(default="", max_length=10000, help_text="")

    # Folder handling (DB-canonical; project.md / projects.yaml deprecated).
    # The project's filesystem folder is its primary workspace
    # (``main_workspace``); the old ``path`` column was folded into it.
    # agentone_dir: the .agentone manifest tree for this project. Blank =
    # central default ~/.agentone/projects/<name> (see get_agentone_dir()).
    # May be any directory; the chosen location type is not stored. Never
    # git-tracked.
    agentone_dir: str = models.CharField(max_length=1024, default="", blank=True)
    # workflow_dir: where this project's task.md / workflow.md definitions live.
    # Blank = <agentone_dir>/workflows. Relative values are resolved against the
    # project folder (its primary workspace), so a public folder in a
    # git-committed checkout travels with the repository.
    workflow_dir: str = models.CharField(max_length=1024, default="", blank=True)
    git_url: str = models.CharField(max_length=1024, default="", blank=True)
    git_ref: str = models.CharField(max_length=255, default="", blank=True)
    # Model-routing policy: when True, every session in this project (including
    # subsessions and forks) may only use non-cloud model offerings.  This is a
    # one-way tightening: a workspace/session may add the restriction, but
    # cannot clear an enabled project policy.
    local_only: bool = models.BooleanField(
        default=False,
        help_text="Never route this project's sessions to cloud models.",
    )
    main_workspace = models.ForeignKey(
        "server.WorkspaceModel", default=None, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="primary_for_projects",
    )

    def observable_keys(self, previous=None):
        return [row_key(self, self.pk), root_key(self)]
    @property
    def path(self) -> str:
        """Return the primary workspace folder (read-only ``path`` alias).

        The DB ``path`` column is gone — a project's folder is its
        ``main_workspace``. Kept as a convenience for templates and runtime
        callers that still read ``project.path``.
        """
        ws = getattr(self, "main_workspace", None)
        return getattr(ws, "path", "") or ""

    def get_agentone_dir(self) -> Path:
        """Return this project's manifest (``.agentone``) directory (no writes).

        Prefers the stored ``agentone_dir``; otherwise derives the legacy
        location from the project folder (``<path>/.agentone``, or ``<path>``
        itself when it already is a manifest dir), else the central default
        ``~/.agentone/projects/<name>``.
        """
        from runtime.paths import central_project_dir

        stored = str(self.agentone_dir or "").strip()
        if stored:
            return Path(stored).expanduser()
        base = str(self.path or "").strip()
        if not base:
            return central_project_dir(self.name or "unnamed")
        path = Path(base).expanduser()
        if path.name == ".agentone" and path.is_dir():
            return path
        return path / ".agentone"

    @property
    def dashboard_index(self) -> Path:
        """Return the dashboard ``index.md`` path for this project."""
        return self.get_agentone_dir() / "dashboard" / "index.md"

    def refresh_from_disk(self, details=None) -> None:
        """Reload this project's manifest tree (agents/skills/scripts/crons) from disk."""
        from registry.loader.load_project_folder import load_scope_dir

        manifest = self.get_agentone_dir()
        if details is None:
            details = []
        load_scope_dir(manifest, self, details=details)
        self.refresh_from_db()
