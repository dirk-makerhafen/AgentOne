"""Resolve definition ids and paths to parsed definitions in a scope.

v1 resolves the workspace scope first, then project, user and global.  Every
candidate is the scope's workflows folder — ``<manifest>/workflows`` by default,
or a project/workspace ``workflow_dir`` override (absolute, or relative to the
scope's working folder).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runtime.paths import ScopeRef
from runtime.workflows.definitions import Definition
from runtime.workflows.errors import DefinitionError
from runtime.workflows.parser import TASK_FILE, WORKFLOW_FILE, definition_id_for, load_definition


@dataclass(frozen=True)
class ResolvedDefinition:
    """A parsed definition plus the scope that owns its folder."""

    definition: Definition
    scope: ScopeRef
    workflows_root: Path | None

    @property
    def id(self) -> str:
        return self.definition.id


def scope_candidates(session: Any = None) -> list[ScopeRef]:
    """Scopes to search, most specific first."""
    scopes: list[ScopeRef] = []
    workspace = getattr(session, "workspace", None) if session is not None else None
    if workspace is not None:
        scopes.append(ScopeRef.for_workspace(workspace))
    project = None
    try:
        project = session.get_project()
    except Exception:  # pylint: disable=broad-exception-caught
        project = None
    if project is None:
        try:
            project = getattr(getattr(session, "model", None), "parent_project", None)
        except Exception:  # pylint: disable=broad-exception-caught
            project = None
    # A session on a project-owned workspace belongs to that project even when
    # the row's own project pointer was never stamped.
    if project is None and workspace is not None:
        project = getattr(workspace, "parent_project", None)
    if project is not None:
        scopes.append(ScopeRef.for_project(project))
    scopes.append(ScopeRef.user_scope())
    scopes.append(ScopeRef.global_scope())

    seen: set[tuple[str, str]] = set()
    unique: list[ScopeRef] = []
    for scope in scopes:
        key = (str(scope.manifest_dir), str(scope.workflows_dir()))
        if key in seen:
            continue
        seen.add(key)
        unique.append(scope)
    return unique


def workflows_root(scope: ScopeRef) -> Path:
    return scope.workflows_dir()


def resolve(task: str, *, session: Any = None, workspace_root: Any = None) -> ResolvedDefinition:
    """Resolve *task* (id or path) to a parsed definition.

    *workspace_root* is accepted for symmetry with ``invoke_task``; the folder
    is resolved from the scopes, and a path outside every scope is registered
    against the caller's workspace scope.
    """
    if not task or not str(task).strip():
        raise DefinitionError("task id is empty")
    raw = str(task).strip()
    scopes = scope_candidates(session)

    explicit = Path(raw).expanduser()
    # An absolute (or ``~``) path is unambiguous: load it directly, errors and all.
    if (explicit.is_absolute() or raw.startswith("~")) and explicit.exists():
        return _load_explicit(explicit, scopes)

    # Scoped search first.  A bare id must not be hijacked by a same-named
    # relative directory: tools run with the workspace as cwd, so e.g.
    # ``buchhaltung/00_eingang`` also exists as a wiki folder next to
    # ``workflows/buchhaltung/00_eingang/workflow.md`` -- resolving it as a
    # cwd-relative path raised "contains neither task.md nor workflow.md".
    tried: list[str] = []
    for scope in scopes:
        root = workflows_root(scope)
        folder = root / raw
        tried.append(str(folder))
        if not _is_definition_folder(folder):
            continue
        definition = load_definition(folder)
        definition.id = definition_id_for(folder, root)
        return ResolvedDefinition(definition=definition, scope=scope, workflows_root=root)

    # Relative explicit paths (``workflows/<id>``, ``./<id>``, a task.md file):
    # prefer the caller's workspace root over the process cwd.
    candidates: list[Path] = []
    if workspace_root:
        candidates.append(Path(workspace_root).expanduser() / raw)
    candidates.append(explicit)
    existing = [candidate for candidate in candidates if candidate.exists()]
    for candidate in existing:
        if _is_definition_path(candidate):
            return _load_explicit(candidate, scopes)
    if existing:
        # Exists but holds no definition: surface that instead of "not found".
        return _load_explicit(existing[0], scopes)

    raise DefinitionError(
        f"workflow definition {raw!r} not found; tried: " + ", ".join(tried)
    )


def _load_explicit(path: Path, scopes: list[ScopeRef]) -> ResolvedDefinition:
    folder = _definition_folder(path)
    scope = _scope_for_folder(folder, scopes)
    definition = load_definition(folder)
    definition.id = _stable_id(definition, folder, scope)
    return ResolvedDefinition(definition=definition, scope=scope, workflows_root=workflows_root(scope))


def _is_definition_folder(folder: Path) -> bool:
    return (folder / TASK_FILE).is_file() or (folder / WORKFLOW_FILE).is_file()


def _is_definition_path(path: Path) -> bool:
    if path.is_dir():
        return _is_definition_folder(path)
    return path.name in (TASK_FILE, WORKFLOW_FILE)


def _definition_folder(path: Path) -> Path:
    if path.is_dir():
        return path
    if path.name in (TASK_FILE, WORKFLOW_FILE):
        return path.parent
    raise DefinitionError(
        f"{path} is not a definition folder or a {TASK_FILE}/{WORKFLOW_FILE} file"
    )


def _scope_for_folder(folder: Path, scopes: list[ScopeRef]) -> ScopeRef:
    target = Path(folder).resolve()
    for scope in scopes:
        try:
            target.relative_to(Path(workflows_root(scope)).resolve())
            return scope
        except ValueError:
            continue
    return scopes[0] if scopes else ScopeRef.global_scope()


def _stable_id(definition: Definition, folder: Path, scope: ScopeRef) -> str:
    """Id for an explicitly resolved folder."""
    root = workflows_root(scope)
    try:
        relative = Path(folder).resolve().relative_to(root.resolve())
        return relative.as_posix()
    except ValueError:
        return definition.id


def resolve_folder(definition_id: str, *, session: Any = None) -> Path:
    """Folder of *definition_id* in the first scope that has it."""
    for scope in scope_candidates(session):
        folder = workflows_root(scope) / definition_id
        if folder.is_dir():
            return folder
    raise DefinitionError(f"workflow definition {definition_id!r} not found")


def local_resolver(workflows_dir: Path) -> Any:
    """Offline resolver for ``validate_workflow`` (CLI/CI).

    Loads a target definition from ``<workflows_dir>/<id>`` without touching
    the database or an install repo.
    """
    root = Path(workflows_dir)

    def resolve(target_id: str) -> Definition | None:
        folder = root / target_id
        if not folder.is_dir():
            return None
        try:
            definition = load_definition(folder)
        except DefinitionError:
            return None
        definition.id = target_id
        return definition

    return resolve


def iter_definitions(manifest_dir: Path) -> list[Path]:
    """Every definition folder under ``<manifest_dir>/workflows``."""
    root = Path(manifest_dir).expanduser() / "workflows"
    if not root.is_dir():
        return []
    folders: list[Path] = []
    for name in ("task.md", "workflow.md"):
        for path in sorted(root.rglob(name)):
            folders.append(path.parent)
    return sorted(set(folders))


def internal_task_version(name: str):
    """Latest ``TaskDefinitionVersion`` of a global internal task.

    Used for workflow helper tasks and ``call_llm_direct``; deliberately not
    resolved through the session's allowlist (the definition is the
    authorization boundary for a workflow run).
    """
    from server.models.tasks.task_definition import TaskDefinition

    definition = (
        TaskDefinition.objects.filter(
            name=name,
            parent_agent__isnull=True,
            parent_skill__isnull=True,
            parent_project__isnull=True,
            parent_workspace__isnull=True,
        )
        .order_by("-pk")
        .first()
    )
    if definition is None:
        return None
    if definition.latest_task_version_id:
        return definition.latest_task_version
    return definition.versions.order_by("-pk").first()
