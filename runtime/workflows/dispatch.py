"""``invoke_task`` — the single entry point for ``task.md`` and ``workflow.md``.

The call never blocks: it returns an :class:`AgentTaskCall`, exactly like a
framework task.  Definitions are resolved directly (never through
``session.get_task``), registered against the install repo and pinned to a
``TaskDefinitionVersion``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from runtime.workflows import registry, validate
from runtime.workflows.definitions import UNSET, Definition, TaskDef, WorkflowDef
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.registration import register
from runtime.workflows.types import TypeMismatch, coerce_input

#: Call arguments used to pin the definition tree of every step target.
STEP_TDV_KEY = "__step_tdvs__"
WORKSPACE_ROOT_KEY = "workspace_root"

#: Call statuses that block reuse of an existing root/step call.
_FAILED_DETAILS = (
    "ENDED_FAILURE_EXCEPTION",
    "ENDED_FAILURE_LOGIC",
    "ENDED_CANCELLED",
    "ENDED_STOPPED",
    "ENDED_SKIPPED",
)


def invoke_task(
    task: str,
    *,
    session: Any,
    workspace_root: Path | str | None = None,
    **inputs: Any,
):
    """Create and dispatch a call for definition *task*.

    Parameters
    ----------
    task:
        Definition id (``timeline/ingest_raw_files``) or a path to the
        definition folder / ``task.md`` / ``workflow.md``.
    session:
        The session the run belongs to.  No default — cron, CLI and tools pass
        their own.
    workspace_root:
        Overrides the session's workspace root (tests, other workspaces).
    **inputs:
        Declared inputs as plain keyword arguments.
    """
    root = _workspace_root(session, workspace_root)
    resolved = registry.resolve(task, session=session, workspace_root=root)
    definition = resolved.definition
    values = resolve_inputs(definition, inputs)

    step_tdvs: dict[str, int] = {}
    if isinstance(definition, WorkflowDef):
        step_tdvs = _prepare_workflow(definition, session, root)
    else:
        validate.validate_task(definition)

    tdv = register(definition, resolved.scope)
    call_kwargs: dict[str, Any] = dict(values)
    call_kwargs[WORKSPACE_ROOT_KEY] = root.as_posix()
    if step_tdvs:
        call_kwargs[STEP_TDV_KEY] = step_tdvs
    return dispatch_pinned(
        tdv,
        session=session,
        task_id=definition.id,
        inputs=call_kwargs,
        timeout=getattr(definition, "timeout", None) if isinstance(definition, TaskDef) else None,
    )


def _workspace_root(session: Any, workspace_root: Any) -> Path:
    if workspace_root is not None:
        return Path(workspace_root).expanduser()
    workspace = getattr(session, "workspace", None) if session is not None else None
    if workspace is not None and getattr(workspace, "path", ""):
        return Path(workspace.path).expanduser()
    raise DefinitionError(
        "no workspace_root available: pass workspace_root or use a session "
        "bound to a workspace"
    )


def _prepare_workflow(
    definition: WorkflowDef, session: Any, root: Path
) -> dict[str, int]:
    """Resolve, validate and register every step target; return ``id -> tdv``."""
    cache: dict[str, tuple[Definition, Any]] = {}

    def resolve_target(target_id: str) -> Definition | None:
        if target_id in cache:
            return cache[target_id][0]
        try:
            resolved = registry.resolve(target_id, session=session, workspace_root=root)
        except DefinitionError:
            return None
        cache[target_id] = (resolved.definition, resolved.scope)
        return resolved.definition

    validate.validate_workflow(definition, resolve_target)

    pinned: dict[str, int] = {}
    for step in definition.steps:
        if step.kind == "gate":
            continue
        target_id = step.target or ""
        if target_id not in cache:
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} cannot resolve {target_id!r}"
            )
        target_definition, scope = cache[target_id]
        tdv = register(target_definition, scope)
        pinned[step.id] = tdv.pk
    return pinned


def resolve_inputs(definition: Definition, provided: dict[str, Any]) -> dict[str, Any]:
    """Validate and coerce call-site inputs against the declaration."""
    declared = definition.inputs
    unknown = [name for name in provided if name not in declared]
    if unknown:
        raise WorkflowValidationError(
            f"{definition.id}: unknown input(s): {', '.join(sorted(unknown))} "
            f"(declared: {', '.join(sorted(declared)) or 'none'})"
        )
    values: dict[str, Any] = {}
    missing: list[str] = []
    for name, spec in declared.items():
        raw = provided.get(name)
        if raw is None:
            if spec.default is not UNSET:
                values[name] = _coerce_default(spec.default, spec.type, definition.id, name)
            elif spec.required:
                missing.append(name)
            else:
                values[name] = None
            continue
        try:
            values[name] = coerce_input(raw, spec.type)
        except TypeMismatch as exc:
            raise WorkflowValidationError(
                f"{definition.id}: input {name!r} must be a {spec.type}: {exc}"
            ) from exc
    if missing:
        raise WorkflowValidationError(
            f"{definition.id}: missing required input(s): {', '.join(sorted(missing))}"
        )
    return values


def _coerce_default(default: Any, type_name: str, definition_id: str, name: str) -> Any:
    if default is None:
        return None
    try:
        return coerce_input(default, type_name)
    except TypeMismatch as exc:
        raise WorkflowValidationError(
            f"{definition_id}: default of input {name!r} is not a {type_name}: {exc}"
        ) from exc


def dispatch_pinned(
    tdv: Any,
    *,
    session: Any,
    task_id: str,
    inputs: dict[str, Any],
    max_subtask_errors: int | None = None,
    max_subtask_error_rate: int | None = None,
    timeout: int | None = None,
    instance_options: dict[str, Any] | None = None,
):
    """Create (or reuse) and dispatch a call on an already pinned version."""
    from server.models.enums.task_enums import TaskCallStatus
    from server.models.tasks.task_instance import TaskInstance

    options: dict[str, Any] = dict(instance_options or {})
    if timeout is not None:
        options.setdefault("time_limit", int(timeout))

    session_version = session.get_version_model()
    instance = TaskInstance.get_or_create(
        task_definition=tdv,
        session_version=session_version,
        kwargs=dict(inputs),
        **options,
    )
    call = find_existing_call(instance, inputs)
    if call is None:
        call = instance.create_call(
            kwargs=dict(inputs),
            max_subtask_errors=max_subtask_errors,
            max_subtask_error_rate=max_subtask_error_rate,
        )
    if call.status != TaskCallStatus.ENDED:
        call.apply_async()
    return call


def find_existing_call(instance: Any, kwargs: dict[str, Any]):
    """Return the newest reusable call for *instance* and *kwargs*, or ``None``.

    Re-invocation reuses an active or successfully ended call so a retried or
    double-clicked dispatch resumes instead of repeating side effects.  A
    failed/skipped call is never reused — it gets a fresh attempt.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall

    arguments_json, _ = AgentTaskCall.create_call_arguments_json(dict(kwargs))
    candidates = (
        AgentTaskCall.objects.filter(task_instance=instance)
        .order_by("-pk")
        .only("pk", "carguments_json", "status_detail")
    )
    for candidate in candidates[:20]:
        if candidate.carguments_json != arguments_json:
            continue
        if candidate.status_detail in _FAILED_DETAILS:
            continue
        return AgentTaskCall.objects.get(pk=candidate.pk)
    return None
