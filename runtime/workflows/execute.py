"""``AgentTaskRun.apply()`` branch for the two workflow execution modes.

``WORKFLOW_TASK`` runs one ``task.md`` (prompt/agent/script).  ``WORKFLOW``
validates ``workflow.md`` and compiles its steps into calls.

Both end by returning an :class:`AgentTaskCall` (the parse or collect call), so
the existing auto-await machinery resolves the run — no new scheduler, no
blocking.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from runtime.runtime_folder import RuntimeFolder
from runtime.workflows import adapters, dispatch, steps, validate
from runtime.workflows.definitions import UNSET, Definition, TaskDef, WorkflowDef
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.parser import load_definition

PARSE_TASK = steps.PARSE_TASK


def execute_definition(run: Any) -> Any:
    """Execute *run* as a workflow task or workflow."""
    from server.models.enums.task_enums import TaskExecutionMode

    tdv = run.task_definition_version
    mode = str(tdv.task_execution_mode)
    folder = Path(RuntimeFolder(tdv).ensure_folder())
    _args, kwargs = run._resolve_run_arguments(timeout=0)

    if mode == str(TaskExecutionMode.WORKFLOW):
        return run_workflow(run, tdv, folder, kwargs)
    if mode == str(TaskExecutionMode.WORKFLOW_TASK):
        return run_task(run, tdv, folder, kwargs)
    raise DefinitionError(f"unsupported workflow execution mode {mode!r}")


# ---------------------------------------------------------------------------
# task.md
# ---------------------------------------------------------------------------

def run_task(run: Any, tdv: Any, folder: Path, kwargs: dict[str, Any]) -> Any:
    definition = _load(folder, tdv)
    if not isinstance(definition, TaskDef):
        raise WorkflowValidationError(
            f"{tdv.task_definition.name}: expected task.md, got workflow.md"
        )
    validate.validate_task(definition)

    session = run.session_version.get_runtime()
    workspace_root = _workspace_root(kwargs, definition, session)
    values = adapters.base_values(definition, kwargs, folder)

    parse_kwargs: dict[str, Any] = {
        "task": definition.id,
        "type": definition.type,
        "output": definition.output.payload() if definition.output is not None else None,
        "outputs": {name: spec.payload() for name, spec in definition.outputs.items()},
        "parser": definition.parser,
        "corrections": definition.corrections,
        "stdout": "",
        "stderr": "",
        # Scope parse-call reuse to this body execution (script stdout
        # alone would otherwise collide across fresh runs).
        dispatch.RUN_KEY: run.agent_task_call_id,
    }

    if definition.type == "script":
        outcome = adapters.run_script(
            definition,
            values,
            folder=folder,
            workspace_root=workspace_root,
            timeout=run.time_limit,
        )
        parse_kwargs.update(
            raw=outcome["stdout"],
            ok=outcome["ok"],
            error=outcome["error"],
            stdout=outcome["stdout"],
            stderr=outcome["stderr"],
            duration_s=outcome["duration_s"],
        )
    elif definition.type == "prompt":
        body_call = adapters.dispatch_prompt(
            session, definition, values, run_owner=run.agent_task_call_id
        )
        parse_kwargs.update(source=body_call, ok=True, error=None)
    elif definition.type == "agent":
        info = adapters.dispatch_agent(
            session,
            definition,
            values,
            folder=folder,
            workspace_root=workspace_root,
            workflow_id=str(kwargs.get("__workflow_id__") or ""),
        )
        parse_kwargs.update(
            source=info["call"],
            child_session_pk=info["child_session_pk"],
            ok=True,
            error=None,
        )
    else:  # pragma: no cover - validate_task rejects unknown types
        raise WorkflowValidationError(f"{definition.id}: unknown type {definition.type!r}")

    return steps.dispatch_helper(
        PARSE_TASK,
        session=session,
        task_id=f"{PARSE_TASK}:{definition.id}",
        inputs=parse_kwargs,
    )


def _workspace_root(kwargs: dict[str, Any], definition: Definition, session: Any) -> Path:
    value = kwargs.get(dispatch.WORKSPACE_ROOT_KEY)
    if value:
        return Path(str(value)).expanduser()
    workspace = getattr(session, "workspace", None)
    if workspace is not None and getattr(workspace, "path", ""):
        return Path(workspace.path).expanduser()
    return Path(definition.folder)


# ---------------------------------------------------------------------------
# workflow.md
# ---------------------------------------------------------------------------

def run_workflow(run: Any, tdv: Any, folder: Path, kwargs: dict[str, Any]) -> Any:
    definition = _load(folder, tdv)
    if not isinstance(definition, WorkflowDef):
        raise WorkflowValidationError(
            f"{tdv.task_definition.name}: expected workflow.md, got task.md"
        )
    session = run.session_version.get_runtime()
    workspace_root = _workspace_root(kwargs, definition, session)
    step_tdvs = dict(kwargs.get(dispatch.STEP_TDV_KEY) or {})

    pinned: dict[str, Any] = {}

    def resolve_target(target_id: str) -> Definition | None:
        if target_id in pinned:
            return pinned[target_id]
        loaded = None
        for candidate in validate.target_candidates(definition, target_id):
            loaded = _load_pinned_target(step_tdvs, candidate)
            if loaded is None:
                loaded = _load_from_snapshot(folder, definition, candidate)
            if loaded is not None:
                break
        if loaded is not None:
            pinned[target_id] = loaded
        return loaded

    validate.validate_workflow(definition, resolve_target)

    workflow_inputs = {}
    for name, spec in definition.inputs.items():
        if name in kwargs:
            workflow_inputs[name] = kwargs.get(name)
        elif spec.default is not UNSET:
            workflow_inputs[name] = spec.default
        else:
            workflow_inputs[name] = None
    return steps.compile_workflow(
        definition,
        session=session,
        step_tdvs={key: int(value) for key, value in step_tdvs.items()},
        workflow_inputs=workflow_inputs,
        workspace_root=workspace_root.as_posix(),
        workflow_dir=folder.as_posix(),
        # This call is the owner of the execution being compiled: its fresh
        # pk scopes step reuse to this run, a retry of this same run
        # (same call) resumes the wrappers it already created.
        run_owner=run.agent_task_call_id,
    )


def _load_pinned_target(step_tdvs: dict[str, Any], target_id: str) -> Definition | None:
    """Load the definition a step pinned, from its runtime snapshot."""
    from server.models.tasks.task_definition_version import TaskDefinitionVersion

    # Fast path: pins minted by dispatch are keyed by absolute definition id.
    ordered = [step_tdvs[target_id]] if target_id in step_tdvs else []
    ordered += [pk for key, pk in step_tdvs.items() if key != target_id]
    for tdv_pk in ordered:
        try:
            tdv = TaskDefinitionVersion.objects.cached_get(pk=int(tdv_pk))
        except (TaskDefinitionVersion.DoesNotExist, TypeError, ValueError):
            continue
        if tdv.task_definition.name != target_id:
            continue
        folder = Path(RuntimeFolder(tdv).ensure_folder())
        definition = _load(folder, tdv)
        return definition
    return None


def _load_from_snapshot(folder: Path, definition: Definition, target_id: str) -> Definition | None:
    """Load a step target from inside this workflow's runtime snapshot.

    Definition folders nest: a workflow's snapshot tree contains its
    sub-workflow/task folders, so relative targets (and targets below
    this workflow's own id) resolve without any pin.  This covers calls
    dispatched before recursive pinning existed; pinned versions above
    always win when present.
    """
    rels: list[str] = []
    if definition.id and (target_id == definition.id or target_id.startswith(definition.id + "/")):
        rel = target_id[len(definition.id):].lstrip("/")
        if rel:
            rels.append(rel)
    rel = target_id[2:] if target_id.startswith("./") else target_id
    if rel and rel != target_id:
        rels.append(rel)
    elif "/" not in target_id:
        rels.append(target_id)
    for rel in rels:
        candidate = Path(folder) / rel
        if (candidate / "task.md").is_file() or (candidate / "workflow.md").is_file():
            loaded = load_definition(candidate)
            loaded.id = target_id if target_id.startswith(f"{definition.id}/") else (
                f"{definition.id}/{rel}" if definition.id else rel
            )
            return loaded
    return None


def _load(folder: Path, tdv: Any) -> Definition:
    definition = load_definition(folder)
    name = getattr(getattr(tdv, "task_definition", None), "name", "") or ""
    if name:
        definition.id = name
    return definition
