"""Catalog of workflow definitions on disk, for the Flows UI.

Definitions are folders under a scope's workflows folder holding exactly one of
``task.md`` / ``workflow.md``.  User and global scopes are always listed; when
``database=True`` the catalog also reads every project and workspace scope (and
their ``workflow_dir`` overrides).  Only the user scope is editable from the UI
for now; the repo, projects and workspaces are read-only here.

Definitions nest: a workflow can keep its steps in child folders that are
themselves definitions (``timeline/daily_summary/find_stall``).  The catalog
page lists only the outermost definition of such a tree - the first folder on
the path that holds a ``task.md`` / ``workflow.md`` - so a workflow and its
steps appear as one entry, not several.  ``find`` still resolves any folder,
nested or not, because runs reference steps by their full id.

Saving validates the source in a temporary folder before anything is written, so
a broken draft never replaces a working definition.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runtime.paths import ScopeRef
from runtime.workflows import registry, validate
from runtime.workflows.definitions import UNSET, Definition, TaskDef, WorkflowDef
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.parser import TASK_FILE, WORKFLOW_FILE, load_definition

KIND_TASK = "task"
KIND_WORKFLOW = "workflow"
TASK_TYPES = ("script", "prompt", "agent")

_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")


@dataclass(frozen=True)
class DefinitionRoot:
    """One workflows folder that definitions are read from.

    ``key`` is stable for links (``user``, ``global``, ``project:<pk>``,
    ``workspace:<pk>``); ``scope`` is the kind.  ``project`` / ``workspace``
    hold the owner row for display only.
    """

    key: str
    scope: str  # "user" | "global" | "project" | "workspace"
    label: str
    path: Path
    editable: bool
    project: Any = None
    workspace: Any = None


@dataclass
class DefinitionInfo:
    id: str
    kind: str
    type: str
    title: str
    description: str
    scope: str
    folder: Path
    editable: bool
    step_count: int = 0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    inputs: list[dict[str, Any]] = field(default_factory=list)
    outputs: list[dict[str, Any]] = field(default_factory=list)
    scope_key: str = ""
    scope_label: str = ""
    scope_path: str = ""
    project_id: int | None = None
    project_name: str = ""
    workspace_id: int | None = None
    workspace_name: str = ""


@dataclass
class DefinitionGroup:
    """Definitions from one root, for the Flows catalog."""

    root: DefinitionRoot
    definitions: list[DefinitionInfo]


def definition_roots() -> list[DefinitionRoot]:
    """The non-database search roots: the editable user scope, then global."""
    user = ScopeRef.user_scope()
    global_scope = ScopeRef.global_scope()
    return [
        DefinitionRoot(
            "user", "user", "User", registry.workflows_root(user), editable=True
        ),
        DefinitionRoot(
            "global", "global", "Global", registry.workflows_root(global_scope), editable=False
        ),
    ]


def scoped_roots() -> list[DefinitionRoot]:
    """Project and workspace roots (requires the database).

    Projects are listed before workspaces.  Display de-duplication keeps the
    project when a workspace inherits its folder; search de-duplication keeps
    the workspace because it is the more specific scope.
    """
    from server.models.project import Project
    from server.models.workspace import WorkspaceModel

    roots: list[DefinitionRoot] = []
    for project in Project.objects.order_by("name", "pk"):
        scope = ScopeRef.for_project(project)
        roots.append(
            DefinitionRoot(
                f"project:{project.pk}",
                "project",
                f"Project · {project.name}",
                scope.workflows_dir(),
                editable=True,
                project=project,
            )
        )
    for workspace in WorkspaceModel.objects.select_related("parent_project").order_by("name", "pk"):
        scope = ScopeRef.for_workspace(workspace)
        roots.append(
            DefinitionRoot(
                f"workspace:{workspace.pk}",
                "workspace",
                f"Workspace · {workspace.name}",
                scope.workflows_dir(),
                editable=True,
                workspace=workspace,
            )
        )
    return roots


def _dedupe_roots(roots: list[DefinitionRoot]) -> list[DefinitionRoot]:
    """Drop duplicate folders in order (first occurrence wins)."""
    seen: set[str] = set()
    unique: list[DefinitionRoot] = []
    for root in roots:
        try:
            key = str(Path(root.path).expanduser().resolve())
        except OSError:
            key = str(root.path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def display_roots(*, database: bool = False) -> list[DefinitionRoot]:
    """Global, user, then every project/workspace, for the catalog page."""
    roots = [*definition_roots()[::-1]]
    if database:
        roots.extend(scoped_roots())
    return _dedupe_roots(roots)


def search_roots(*, database: bool = False) -> list[DefinitionRoot]:
    """Most-specific first, matching the engine's resolution order."""
    roots: list[DefinitionRoot] = []
    if database:
        roots.extend(reversed(scoped_roots()))
    roots.extend(definition_roots())
    return _dedupe_roots(roots)


def all_roots(*, database: bool = False) -> list[DefinitionRoot]:
    """Backwards-compatible alias for :func:`display_roots`."""
    return display_roots(database=database)


def root_by_key(key: str, *, database: bool = True) -> DefinitionRoot | None:
    if not key:
        return None
    for root in display_roots(database=database):
        if root.key == key:
            return root
    return None


def editable_roots(*, database: bool = False) -> list[DefinitionRoot]:
    """Roots a new definition may be written to (everything but global)."""
    return [root for root in display_roots(database=database) if root.editable]


def editable_root() -> DefinitionRoot:
    return next(root for root in definition_roots() if root.editable)


def _kind_of(folder: Path) -> str:
    return KIND_WORKFLOW if (folder / WORKFLOW_FILE).is_file() else KIND_TASK


def _id_for(folder: Path, root: Path) -> str:
    return Path(folder).relative_to(root).as_posix()


def _folders(root: DefinitionRoot, *, top_level_only: bool = True) -> list[Path]:
    """Definition folders in *root*, outermost only unless *top_level_only*.

    A folder is nested when an ancestor folder (inside the root) also holds a
    definition file; such a folder is a step of that ancestor, not a catalog
    entry of its own.
    """
    if not root.path.is_dir():
        return []
    folders = sorted(
        {path.parent for name in (TASK_FILE, WORKFLOW_FILE) for path in root.path.rglob(name)}
    )
    if top_level_only:
        folders = [folder for folder in folders if not _is_nested(folder, root.path)]
    return folders


def _is_nested(folder: Path, root_path: Path) -> bool:
    """True when a definition lives in one of *folder*'s ancestors inside the root."""
    root_path = Path(root_path)
    try:
        relative = Path(folder).relative_to(root_path)
    except ValueError:
        return False
    for ancestor in relative.parents:
        if ancestor == Path("."):
            return False
        candidate = root_path / ancestor
        if (candidate / TASK_FILE).is_file() or (candidate / WORKFLOW_FILE).is_file():
            return True
    return False


def list_definitions(
    *, database: bool = False, roots: list[DefinitionRoot] | None = None
) -> list[DefinitionInfo]:
    """Every top-level definition in every root; the first root wins on id clashes."""
    candidates = roots if roots is not None else search_roots(database=database)
    resolver = _resolver(candidates)
    seen: set[str] = set()
    infos: list[DefinitionInfo] = []
    for root in candidates:
        for folder in _folders(root):
            definition_id = _id_for(folder, root.path)
            if definition_id in seen:
                continue
            seen.add(definition_id)
            infos.append(describe(folder, definition_id, root, resolver=resolver))
    return infos


def list_groups(*, database: bool = False) -> list[DefinitionGroup]:
    """Top-level definitions grouped by root, without id shadowing.

    Empty scopes are omitted.  Nested step definitions are left out: the
    workflow that owns them is their catalog entry.
    """
    resolver = _resolver(search_roots(database=database))
    groups: list[DefinitionGroup] = []
    for root in display_roots(database=database):
        definitions = [
            describe(folder, _id_for(folder, root.path), root, resolver=resolver)
            for folder in _folders(root)
        ]
        if definitions:
            groups.append(DefinitionGroup(root=root, definitions=definitions))
    return groups


def flatten_groups(groups: list[DefinitionGroup]) -> list[DefinitionInfo]:
    return [info for group in groups for info in group.definitions]


def describe(
    folder: Path,
    definition_id: str,
    root: DefinitionRoot,
    *,
    resolver=None,
) -> DefinitionInfo:
    """Summary of one folder, including full validation and warnings.

    Parsing problems and semantic problems (unknown step targets, missing
    references, type mismatches) both land in ``error``; authoring mistakes
    that still run are collected in ``warnings``.  A broken definition is
    listed with its error instead of being hidden.
    """
    info = DefinitionInfo(
        id=definition_id,
        kind=_kind_of(folder),
        type="workflow" if _kind_of(folder) == KIND_WORKFLOW else "",
        title="",
        description="",
        scope=root.scope,
        folder=folder,
        editable=root.editable,
        scope_key=root.key,
        scope_label=root.label,
        scope_path=Path(root.path).as_posix(),
        project_id=getattr(root.project, "pk", None) if root.project is not None else None,
        project_name=getattr(root.project, "name", "") if root.project is not None else "",
        workspace_id=getattr(root.workspace, "pk", None) if root.workspace is not None else None,
        workspace_name=getattr(root.workspace, "name", "") if root.workspace is not None else "",
    )
    try:
        definition = load_definition(folder)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        info.error = str(exc)
        return info
    # The root-relative id is authoritative (as in ``manage.py workflow
    # validate``): the parser's path fallback loses segments for nested
    # definitions under a custom ``workflow_dir``, which would break
    # relative step targets in ``validate_workflow``.
    definition.id = definition_id
    info.title = definition.title or definition_id
    info.description = definition.description
    if isinstance(definition, TaskDef):
        info.type = definition.type
    else:
        info.step_count = len(definition.steps)
    info.inputs = input_fields(definition)
    info.outputs = output_fields(definition)
    try:
        info.warnings = validate.warnings_for(definition)
    except Exception:  # pylint: disable=broad-exception-caught
        info.warnings = []
    try:
        if isinstance(definition, TaskDef):
            validate.validate_task(definition)
        else:
            validate.validate_workflow(definition, resolver or _resolver())
    except Exception as exc:  # pylint: disable=broad-exception-caught
        info.error = str(exc)
    return info


def find(
    definition_id: str, *, database: bool = False, roots: list[DefinitionRoot] | None = None
) -> DefinitionInfo:
    """The definition with *definition_id*, from the first root that has it."""
    candidates = roots if roots is not None else search_roots(database=database)
    resolver = _resolver(candidates)
    for root in candidates:
        folder = root.path / definition_id
        if (folder / TASK_FILE).is_file() or (folder / WORKFLOW_FILE).is_file():
            return describe(folder, definition_id, root, resolver=resolver)
    raise DefinitionError(f"workflow definition {definition_id!r} not found")


def find_in_root(
    definition_id: str,
    root: DefinitionRoot | None,
    *,
    roots: list[DefinitionRoot] | None = None,
) -> DefinitionInfo:
    """The definition with *definition_id* in exactly *root*.

    *roots* (search order, most specific first) is used to resolve step targets
    for validation; without it only the non-database roots are considered.
    """
    folder = root.path / definition_id if root is not None else None
    if folder is None or not (
        (folder / TASK_FILE).is_file() or (folder / WORKFLOW_FILE).is_file()
    ):
        raise DefinitionError(f"workflow definition {definition_id!r} not found")
    resolver = _resolver(roots if roots is not None else definition_roots())
    return describe(folder, definition_id, root, resolver=resolver)


def read_source(folder: Path) -> str:
    for name in (TASK_FILE, WORKFLOW_FILE):
        path = Path(folder) / name
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise DefinitionError(f"{folder} contains neither task.md nor workflow.md")


def _file_name(kind: str) -> str:
    return WORKFLOW_FILE if kind == KIND_WORKFLOW else TASK_FILE


def kind_from_source(source: str) -> str:
    """``workflow`` when the frontmatter says ``type: workflow``, else ``task``."""
    import frontmatter

    try:
        metadata = frontmatter.loads(source or "").metadata
    except Exception:  # pylint: disable=broad-exception-caught
        return KIND_TASK
    return KIND_WORKFLOW if str(metadata.get("type") or "").strip().lower() == KIND_WORKFLOW else KIND_TASK


def _resolver(roots: list[DefinitionRoot] | None = None):
    """Resolve workflow targets across every root, in search order."""
    candidates = roots if roots is not None else definition_roots()
    resolvers = [registry.local_resolver(root.path) for root in candidates]

    def resolve(target_id: str) -> Definition | None:
        for resolver in resolvers:
            found = resolver(target_id)
            if found is not None:
                return found
        return None

    return resolve


def validate_source(
    definition_id: str, kind: str, source: str, *, roots: list[DefinitionRoot] | None = None
) -> Definition:
    """Parse and validate *source* as the definition *definition_id*.

    Works in a temporary folder, so nothing is written.  Raises
    :class:`WorkflowValidationError` / :class:`DefinitionError` on the first
    problem found.
    """
    if kind not in (KIND_TASK, KIND_WORKFLOW):
        raise WorkflowValidationError(f"unknown kind {kind!r}")
    validate.validate_definition_id(definition_id)
    if not (source or "").strip():
        raise WorkflowValidationError("the source is empty")
    scratch = Path(tempfile.mkdtemp(prefix="agentone-flow-check-"))
    try:
        folder = scratch / definition_id
        folder.mkdir(parents=True)
        (folder / _file_name(kind)).write_text(source, encoding="utf-8")
        definition = load_definition(folder)
        definition.id = definition_id
        if isinstance(definition, TaskDef):
            validate.validate_task(definition)
        else:
            validate.validate_workflow(definition, _resolver(roots))
        return definition
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def save_definition(
    definition_id: str,
    kind: str,
    source: str,
    *,
    root: DefinitionRoot | None = None,
    roots: list[DefinitionRoot] | None = None,
) -> Definition:
    """Validate and write *source* into *root* (default: the user scope).

    Replaces an existing definition of the same id in that scope.  When the
    kind changes, the other file is removed so the folder keeps exactly one
    definition file.
    """
    target = root or editable_root()
    resolver_roots = roots if roots is not None else [target, *definition_roots()]
    definition = validate_source(definition_id, kind, source, roots=resolver_roots)
    folder = target.path / definition_id
    folder.mkdir(parents=True, exist_ok=True)
    target_file = folder / _file_name(kind)
    temporary = target_file.with_suffix(target_file.suffix + ".tmp")
    temporary.write_text(source, encoding="utf-8")
    os.replace(temporary, target_file)
    other = folder / _file_name(KIND_TASK if kind == KIND_WORKFLOW else KIND_WORKFLOW)
    if other.is_file():
        other.unlink()
    return definition


def create_definition(
    domain: str,
    name: str,
    kind: str,
    source: str,
    *,
    root: DefinitionRoot | None = None,
    roots: list[DefinitionRoot] | None = None,
) -> str:
    """Create ``<domain>/<name>`` in *root* (default: the user scope)."""
    domain = (domain or "").strip()
    name = (name or "").strip()
    if not _DOMAIN_RE.match(domain) or not _DOMAIN_RE.match(name):
        raise WorkflowValidationError(
            "domain and name must be lowercase letters, digits and underscores, "
            "starting with a letter or digit"
        )
    definition_id = f"{domain}/{name}"
    target = root or editable_root()
    existing = [target] if root is not None else definition_roots()
    for candidate in existing:
        if (candidate.path / definition_id).exists():
            raise WorkflowValidationError(f"{definition_id} already exists")
    save_definition(definition_id, kind, source, root=target, roots=roots)
    return definition_id


def input_fields(definition: Definition) -> list[dict[str, Any]]:
    """Declared inputs as form rows for the run form."""
    rows: list[dict[str, Any]] = []
    for name, spec in definition.inputs.items():
        default = "" if spec.default is UNSET or spec.default is None else spec.default
        if isinstance(default, (list, dict)):
            default = "\n".join(map(str, default)) if isinstance(default, list) else ""
        rows.append(
            {
                "name": name,
                "type": spec.type,
                "description": spec.description,
                "required": spec.required,
                "default": default,
                "multiline": spec.type in ("list[str]", "list[path]", "json"),
                "boolean": spec.type == "bool",
            }
        )
    return rows


def output_fields(definition: Definition) -> list[dict[str, Any]]:
    """Declared outputs as label rows (name, type, description)."""
    if isinstance(definition, TaskDef):
        if definition.output is not None:
            return [
                {
                    "name": "result",
                    "type": definition.output.type,
                    "description": definition.output.description,
                }
            ]
        return [
            {"name": name, "type": spec.type, "description": spec.description}
            for name, spec in definition.outputs.items()
        ]
    return [
        {"name": name, "type": binding.type, "description": binding.description}
        for name, binding in definition.outputs.items()
    ]


def graph_layers(definition: WorkflowDef) -> list[list[str]]:
    """Step ids grouped into dependency layers (left to right)."""
    from runtime.workflows.steps import dependencies

    edges = dependencies(definition)
    depth: dict[str, int] = {}

    def level(step_id: str, trail: tuple[str, ...] = ()) -> int:
        if step_id in depth:
            return depth[step_id]
        if step_id in trail:  # cycles are rejected by validation
            return 0
        parents = [p for p in edges.get(step_id, ()) if p in {s.id for s in definition.steps}]
        depth[step_id] = 1 + max((level(p, trail + (step_id,)) for p in parents), default=-1)
        return depth[step_id]

    layers: dict[int, list[str]] = {}
    for step in definition.steps:
        layers.setdefault(level(step.id), []).append(step.id)
    return [layers[index] for index in sorted(layers)]


TEMPLATES: dict[str, str] = {
    "script": """---
type: script
title: New script task
description: What this task does
inputs:
  name:
    type: str
    description: Who to greet
    required: true
output:
  type: str
  description: The greeting
---
printf 'Hello %s\\n' "$TASK_INPUT_NAME"
""",
    "prompt": """---
type: prompt
title: New prompt task
description: What this task does
inputs:
  text:
    type: str
    description: Text to summarise
output:
  type: str
  description: The summary
---
Summarise the following text in three sentences:

{{ text }}
""",
    "agent": """---
type: agent
title: New agent task
description: What this task does
inputs:
  path:
    type: path
    description: File to review
output:
  type: str
  description: Review notes
---
Read the file at {{ path }} and list the problems you find.
Finish by calling final_result with the list.
""",
    "workflow": """---
type: workflow
title: New workflow
description: What this workflow does
outputs:
  decision:
    type: str
    description: The decision taken at the review gate
    from: "{{ steps.review.outputs.decision }}"
---

```yaml
steps:
  - id: review
    gate:
      title: Review
      instructions: Decide how to continue.
      actions:
        - id: approve
          label: Approve
        - id: reject
          label: Reject
```
""",
}


def template_source(kind: str, task_type: str = "script") -> str:
    if kind == KIND_WORKFLOW:
        return TEMPLATES["workflow"]
    return TEMPLATES.get(task_type, TEMPLATES["script"])
