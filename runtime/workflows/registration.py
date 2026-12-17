"""Lazy registration of definitions as ``TaskDefinition`` / version rows.

A definition folder is synced into the scope's install repo, its git tree SHA
becomes ``TaskDefinitionVersion.commit``, and the version is created on first
use.  Identical content always maps to the same tree SHA, so re-invoking a
definition reuses the row; editing any file in the folder mints a new version.

The extracted runtime copy is produced on demand by
:class:`runtime.runtime_folder.RuntimeFolder` — there is no second cache.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from registry.install_repo import InstallRepo
from runtime.paths import ScopeRef
from runtime.workflows.definitions import UNSET, Definition, TaskDef
from runtime.workflows.errors import DefinitionError
from server.models.enums.task_enums import TaskExecutionMode, TaskType
from server.models.tasks.task_definition import TaskDefinition
from server.models.tasks.task_definition_version import TaskDefinitionVersion

_JSON_TYPES = {
    "str": "string",
    "path": "string",
    "int": "integer",
    "bool": "boolean",
    "json": "object",
    "list[str]": "array",
    "list[path]": "array",
    "none": "null",
}


def execution_mode(definition: Definition) -> str:
    return (
        TaskExecutionMode.WORKFLOW
        if definition.kind == "workflow"
        else TaskExecutionMode.WORKFLOW_TASK
    )


def definition_digest(folder: Path) -> str:
    """Stable content digest of a definition folder (all files, sorted)."""
    digest = hashlib.sha256()
    for path in sorted(Path(folder).rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(folder).as_posix()
        digest.update(relative.encode())
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
        digest.update(b"\0")
    return digest.hexdigest()


def _sync_if_changed(repo: InstallRepo, scope: ScopeRef, folder: Path) -> None:
    """Sync the scope's manifest tree only when *folder*'s content changed.

    ``sync()`` copies the whole manifest tree (agents, skills, scripts, …), so
    running it on every ``invoke_task`` would be far too expensive.  The last
    synced digest is stored per folder under the scope's cache; an edit changes
    the digest and triggers a fresh sync, so the install repo always has the
    current content before the tree SHA is read.
    """
    folder = Path(folder)
    digest = definition_digest(folder)
    marker_dir = scope.cache_dir() / "workflows"
    marker = marker_dir / (hashlib.sha1(str(folder.resolve()).encode()).hexdigest() + ".digest")
    try:
        if marker.read_text(encoding="utf-8").strip() == digest:
            return
    except OSError:
        pass
    repo.sync()
    try:
        marker_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text(digest, encoding="utf-8")
    except OSError:
        pass


def definition_schema(definition: Definition) -> dict[str, Any]:
    """JSON-schema-like description of the declared inputs/outputs.

    Stored in ``TaskDefinitionVersion.function_schema`` so the UI can render a
    form and a later tool exposure needs no second schema language.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, spec in definition.inputs.items():
        entry: dict[str, Any] = {
            "type": _JSON_TYPES.get(spec.type, "string"),
            "description": spec.description,
            "x-agentone-type": spec.type,
        }
        if "list[" in spec.type:
            entry["items"] = {"type": "string"}
        if spec.default is not UNSET and spec.default is not None:
            entry["default"] = spec.default
        properties[name] = entry
        if spec.required:
            required.append(name)

    if definition.kind == "task":
        outputs = (
            {"result": definition.output} if definition.output is not None
            else dict(definition.outputs)
        )
    else:
        outputs = {name: binding for name, binding in definition.outputs.items()}

    return {
        "type": "object",
        "title": definition.title or definition.id,
        "description": definition.description,
        "properties": properties,
        "required": required,
        "outputs": {
            name: {
                "type": _JSON_TYPES.get(spec.type, "string"),
                "description": spec.description,
                "x-agentone-type": spec.type,
            }
            for name, spec in outputs.items()
        },
        "x-agentone-kind": definition.kind,
        "x-agentone-definition": definition.id,
    }


def scope_owner(scope: ScopeRef) -> dict[str, Any]:
    """``TaskDefinition`` ownership kwargs for *scope*."""
    owner: dict[str, Any] = {
        "parent_skill": None,
        "parent_agent": None,
        "parent_project": None,
        "parent_workspace": None,
    }
    if scope.kind == "workspace":
        from server.models.workspace import WorkspaceModel

        owner["parent_workspace"] = WorkspaceModel.objects.filter(pk=_int_key(scope)).first()
    elif scope.kind == "project":
        from server.models.project import Project

        owner["parent_project"] = Project.objects.filter(pk=_int_key(scope)).first()
    return owner


def _int_key(scope: ScopeRef) -> int | None:
    try:
        return int(scope.key)
    except (TypeError, ValueError):
        return None


def register(definition: Definition, scope: ScopeRef) -> TaskDefinitionVersion:
    """Sync, hash and register *definition*; return its pinned version."""
    repo = InstallRepo.for_scope(scope)
    try:
        _sync_if_changed(repo, scope, definition.folder)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise DefinitionError(
            f"cannot sync {definition.folder} into the install repo: {exc}"
        ) from exc

    commit = repo.tree_sha(definition.folder)
    owner = scope_owner(scope)
    group_name = "/".join(definition.id.split("/")[:-1])

    task_definition, _ = TaskDefinition.objects.get_or_create(
        name=definition.id,
        parent_skill=None,
        parent_agent=None,
        parent_project=owner["parent_project"],
        parent_workspace=owner["parent_workspace"],
        defaults={"group_name": group_name},
    )
    if task_definition.group_name != group_name:
        task_definition.atomic_update(group_name=group_name)

    expected_time_limit = (
        getattr(definition, "timeout", None) if definition.kind == "task" else None
    )
    existing = TaskDefinitionVersion.objects.filter(
        task_definition=task_definition, commit=commit
    ).first()
    if existing is not None:
        if existing.time_limit != expected_time_limit:
            # Engine-side defaults can change without the definition files
            # changing (the commit is their tree hash), e.g. the timeout
            # default. Resync instead of enforcing the stale limit on
            # every future run of this version; already-created runs carry
            # their own time_limit copy and are unaffected.
            existing.atomic_update(time_limit=expected_time_limit)
        if task_definition.latest_task_version_id != existing.pk:
            task_definition.atomic_update(latest_task_version=existing)
        return existing

    version = TaskDefinitionVersion.objects.create(
        task_definition=task_definition,
        description=(definition.description or definition.title or definition.id),
        function_schema=definition_schema(definition),
        task_type=TaskType.TASK,
        task_execution_mode=execution_mode(definition),
        bound=False,
        path=Path(definition.file).resolve().as_posix(),
        commit=commit,
        time_limit=expected_time_limit,
        max_retries=0,
        retry_delay=0,
        max_subtask_errors=0,
        max_subtask_error_rate=0,
        limit_subtask_parallel_runs=0,
        limit_per_instance_parallel_runs=1,
    )
    task_definition.atomic_update(latest_task_version=version)
    return version


def register_task_for_step(definition: TaskDef, scope: ScopeRef) -> TaskDefinitionVersion:
    """Register the ``task.md`` a workflow step points at."""
    return register(definition, scope)


def describe(definition: Definition) -> str:
    return json.dumps(
        {"id": definition.id, "kind": definition.kind},
        ensure_ascii=False,
    )
