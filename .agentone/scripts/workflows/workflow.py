"""Unified agent-facing tool for the workflow layer.

One entry point for discovering, inspecting, validating, running and stopping
``task.md`` / ``workflow.md`` definitions, plus a small persisted settings store
for this tool.

Actions
-------
``list``
    Top-level definitions (like the Flows UI), or every definition below a
    given path when one is passed.
``start``
    Start a run in the calling session (like ``workflow_run``), so the run
    uses this session's model, routing, workspace and settings.  Refuses when
    the definition already has an active run.  A completion notice is steered
    into the calling session when the run ends (success, failure or stop); an
    idle session gets a fresh turn instead.
``stop``
    Stop the active run(s) of a definition, or one explicit ``run_id``.
``show``
    A definition's path/source/last run ids, or one run's step tree.
``result``
    The typed result of the latest (or an explicit) finished run.
``validate``
    Parse and validate a definition, returning errors and warnings.
``set_workflow_root`` / ``get_workflow_root``
    Read or write the extra definition root used by this tool.

Settings are stored per workspace under ``<agentone var>/workflow-tool/settings.json``.
``workflow_root`` is an extra definition root searched before the standard
scopes; ``$WORKSPACE_ROOT`` in its value expands to the session workspace path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from runtime.session.session import Session

DEFINITION_FILES = ("task.md", "workflow.md")
DEFAULT_SETTINGS: dict[str, Any] = {"workflow_root": ""}
ACTIONS = (
    "list",
    "start",
    "stop",
    "show",
    "result",
    "validate",
    "set_workflow_root",
    "get_workflow_root",
)


# ---------------------------------------------------------------------------
# Public tool
# ---------------------------------------------------------------------------

def workflow(
    _session: Session,
    action: str,
    source: str = "",
    run_id: int = 0,
    inputs: dict[str, Any] | None = None,
    directory: str = "",
    **extra_inputs: Any,
) -> tuple[bool, dict]:
    """Work with workflow/task definitions and their runs.

    Args:
        action: One of ``list``, ``start``, ``stop``, ``show``, ``result``,
            ``validate``, ``set_workflow_root`` or ``get_workflow_root``.
        source: Definition id (``buchhaltung/foobar``) or path.  For ``list``
            it is an optional prefix.  For ``show``, ``result`` and ``stop``
            it is optional when ``run_id`` is given.
        run_id: Optional workflow run id (the root call pk) for ``show``,
            ``result`` and ``stop``.
        inputs: Declared workflow inputs for ``start`` as an object (or a JSON
            object string).  Extra keyword arguments are merged into it.
        directory: Value for ``set_workflow_root``.  Empty clears it.
        **extra_inputs: Workflow inputs for ``start`` passed directly as
            keyword arguments (``workflow(action="start", source="x",
            limit=10)``).

    Returns:
        ``(ok, payload)``.  ``payload`` is the requested data, or an ``error``
        key when ``ok`` is false.
    """
    try:
        words = str(action or "").strip().split()
        if not words:
            return False, {"error": "action is required", "actions": list(ACTIONS)}
        verb = words[0]

        if verb == "list":
            return _list_action(_session, source)
        if verb == "start":
            merged = _merge_inputs(inputs, extra_inputs)
            return _start_action(_session, source, merged)
        if verb == "stop":
            return _stop_action(_session, source, run_id)
        if verb == "show":
            return _show_action(_session, source, run_id)
        if verb == "result":
            return _result_action(_session, source, run_id)
        if verb == "validate":
            return _validate_action(_session, source)
        if verb == "set_workflow_root":
            return _set_workflow_root(_session, directory)
        if verb == "get_workflow_root":
            return _get_workflow_root(_session)
        return False, {
            "error": f"unknown action {verb!r}",
            "actions": list(ACTIONS),
        }
    except Exception as exc:  # pylint: disable=broad-exception-caught
        from runtime.workflows.errors import DefinitionError, WorkflowValidationError

        if isinstance(exc, (DefinitionError, WorkflowValidationError)):
            return False, {"error": str(exc)}
        return False, {"error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

def _list_action(session: Session, prefix: str) -> tuple[bool, dict]:
    from runtime.workflows import catalog

    prefix = (prefix or "").strip().strip("/")
    roots = _roots(session)
    if not prefix:
        infos = catalog.list_definitions(database=True, roots=roots)
        return True, {
            "definitions": [_summary(info) for info in infos],
            "count": len(infos),
            "roots": _root_rows(roots),
        }
    rows = _list_under(roots, prefix)
    return True, {
        "path": prefix,
        "definitions": rows,
        "count": len(rows),
        "roots": _root_rows(roots),
    }


def _list_under(roots: list[Any], prefix: str) -> list[dict]:
    """Every definition folder below *prefix*, nested steps included."""
    from runtime.workflows import catalog

    seen: set[str] = set()
    rows: list[dict] = []
    resolver = _resolver(roots)
    for root in roots:
        base = Path(root.path).expanduser()
        if not base.is_dir():
            continue
        folders = sorted(
            {path.parent for name in DEFINITION_FILES for path in base.rglob(name)}
        )
        for folder in folders:
            try:
                definition_id = folder.relative_to(base).as_posix()
            except ValueError:
                continue
            if not definition_id.startswith(prefix + "/"):
                continue
            if definition_id in seen:
                continue
            seen.add(definition_id)
            try:
                info = catalog.describe(folder, definition_id, root, resolver=resolver)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                rows.append({"id": definition_id, "path": str(folder), "error": str(exc)})
                continue
            rows.append(_summary(info))
    return rows


# ---------------------------------------------------------------------------
# start / stop
# ---------------------------------------------------------------------------

def _start_action(session: Session, definition: str, inputs: dict[str, Any]) -> tuple[bool, dict]:
    from runtime.workflows.dispatch import invoke_task

    info = _find_info(session, definition)
    canonical = info.id
    active = _active_roots(canonical)
    if active:
        return False, {
            "error": f"workflow {canonical!r} is already active",
            "active_runs": [_call_row(call) for call in active],
        }

    # Run in its own WORKFLOW_RUN session: no parent session link or chat
    # context, but the caller's model/routing settings and workspace are
    # copied so the run behaves like the chat that started it.  Being its own
    # session root call is what makes show/result/stop and the Flows UI find it.
    from runtime.context_manager import ContextTracker

    target = _start_target(session, canonical)
    run_session = _new_run_session(session, canonical)
    try:
        # Do not attach the run root to the calling tool call's taskrun:
        # the run is a top-level call in its own session.
        with ContextTracker(None):
            call = invoke_task(target, session=run_session, **inputs)
    except Exception:
        run_session.model.delete()
        raise
    notice = _schedule_notification(session, canonical, call)
    return True, {
        "definition": canonical,
        "path": str(info.folder),
        "run_id": call.pk,
        "status": "started",
        "notification_call_id": notice.pk if notice is not None else None,
    }


def _new_run_session(session: Session, definition: str):
    """Create a fresh ``WORKFLOW_RUN`` session without the caller's context.

    No ``parent_session``/``parent_session_version`` link and no history anchor:
    the run only gets a snapshot of the caller's session settings (model,
    routing, ...) and workspace.  It is its own session root.
    """
    import uuid

    from runtime.session.session import Session
    from server.models.enums.session_enums import SessionType

    agent_version = session.agent.get_version_model()
    parent_version = session.get_version_model()
    parent_settings = getattr(parent_version, "session_settings", None)
    settings = (
        agent_version.clone_settings(parent_settings)
        if parent_settings is not None
        else None
    )
    session_version = agent_version.get_or_create_session(
        name=f"flow:{definition}:{uuid.uuid4().hex[:8]}",
        description=f"Workflow run of {definition}",
        display_name=f"Run · {definition}",
        workspace=getattr(session, "workspace", None),
        session_type=SessionType.WORKFLOW_RUN,
        group_key="workflow:run",
        settings=settings,
    )
    child = Session(
        session_model=session_version.session, pinned_session_version=session_version
    )
    workspace = getattr(session, "workspace", None)
    project = getattr(session.model, "parent_project", None) or getattr(
        workspace, "parent_project", None
    )
    if project is not None and child.model.parent_project_id != project.pk:
        child.model.atomic_update(parent_project=project)
    return child


def _schedule_notification(session: Session, definition: str, root_call: Any):
    """Queue a completion notice in the caller session, tied to *root_call*.

    The notice call takes the workflow root as an argument reference, so it
    runs only after the run ends (``__on_ref_failure__: wait`` keeps it alive
    for failed/stopped runs too).  Returns ``None`` when the internal task is
    not registered.
    """
    from runtime.workflows import dispatch, registry

    tdv = registry.internal_task_version("workflow_notify")
    if tdv is None:
        return None
    return dispatch.dispatch_pinned(
        tdv,
        session=session,
        task_id=f"workflow_notify:{root_call.pk}",
        inputs={
            "workflow": definition,
            "run_id": root_call.pk,
            "result": root_call,
            "__on_ref_failure__": "wait",
            "start_turn": True,
        },
        reuse_ended=False,
    )


def _start_target(session: Session, definition: str) -> str:
    """Prefer the configured ``workflow_root`` copy, else the normal id."""
    custom = _workflow_root(session)
    if custom is not None:
        folder = custom / definition
        if _is_definition_folder(folder):
            return str(folder)
    return definition


def _stop_action(session: Session, definition: str, run_id: int) -> tuple[bool, dict]:
    from server.models.enums.task_enums import TaskCallStatus
    from server.models.tasks.agent_task_call import AgentTaskCall
    from runtime.workflows import runs

    if run_id:
        root = _root_call(int(run_id))
        if root is None:
            return False, {"error": f"workflow run {run_id} not found"}
        if definition and root.task_definition.name != definition:
            return False, {
                "error": f"run {run_id} belongs to {root.task_definition.name!r}, not {definition!r}"
            }
        targets = [root]
    else:
        if not definition:
            return False, {"error": "definition or run_id is required"}
        definition = _canonical_id(session, definition)
        targets = list(_active_roots(definition))
        if not targets:
            return False, {"error": f"no active run for {definition!r}"}

    stopped = []
    for root in targets:
        if root.status == TaskCallStatus.ENDED:
            continue
        if root.session_id == session.model.pk:
            # The run lives in the calling session (the unified tool's start
            # path).  Stopping the whole session would kill the caller's turn,
            # so end the run root first (reads as stopped, not failed) and then
            # cancel only its descendants.
            from django.utils import timezone

            from server.models.enums.task_enums import TaskCallStatusDetail
            from runtime.tasks.call_scheduler import CallScheduler
            from runtime.workflows import runs as run_helpers

            in_tree = AgentTaskCall.objects.filter(
                session_root_task_id=root.pk
            ).exclude(status=TaskCallStatus.ENDED).count()
            AgentTaskCall.atomic_update_by_pk(
                root.pk,
                expect={
                    "status__in": [
                        TaskCallStatus.NEW,
                        TaskCallStatus.WAITING,
                        TaskCallStatus.ACTIVE,
                    ]
                },
                status=TaskCallStatus.ENDED,
                status_detail=TaskCallStatusDetail.ENDED_STOPPED,
                ended_at=timezone.now(),
            )
            CallScheduler.cancel_root_tasktree(root.pk)
            run_helpers._release_argument_dependents(root.pk)  # pylint: disable=protected-access
            stopped.append({"run_id": root.pk, "cancelled_calls": in_tree})
        else:
            cancelled = runs.stop_run(root)
            stopped.append({"run_id": root.pk, "cancelled_calls": cancelled})
    if not stopped:
        return False, {"error": "nothing to stop: the run(s) already ended"}
    return True, {"stopped": stopped}


# ---------------------------------------------------------------------------
# show / result
# ---------------------------------------------------------------------------

def _show_action(session: Session, definition: str, run_id: int) -> tuple[bool, dict]:
    from runtime.workflows import catalog

    if run_id:
        view = _load_run(int(run_id))
        if view is None:
            return False, {"error": f"workflow run {run_id} not found"}
        if definition and view.definition_id != definition:
            return False, {
                "error": f"run {run_id} belongs to {view.definition_id!r}, not {definition!r}"
            }
        return True, _run_detail(view)

    info = _find_info(session, definition)
    return True, {
        "definition": _summary(info),
        "path": str(info.folder),
        #"source": catalog.read_source(info.folder),
        "last_runs": [_call_row(call) for call in _runs_of(info.id, limit=10)],
    }


def _result_action(session: Session, definition: str, run_id: int) -> tuple[bool, dict]:
    from server.models.enums.task_enums import TaskCallStatus

    if run_id:
        root = _root_call(int(run_id))
        if root is None:
            return False, {"error": f"workflow run {run_id} not found"}
        if definition and root.task_definition.name != definition:
            return False, {
                "error": f"run {run_id} belongs to {root.task_definition.name!r}, not {definition!r}"
            }
    else:
        definition = _canonical_id(session, definition)
        if not definition:
            return False, {"error": "definition or run_id is required"}
        active = _active_roots(definition)
        if active:
            return False, {
                "error": f"workflow {definition!r} is active; its result is not final yet",
                "active_runs": [_call_row(call) for call in active],
            }
        root = _latest_run(definition)
        if root is None:
            return False, {"error": f"workflow {definition!r} was never run"}

    if root.status != TaskCallStatus.ENDED:
        return False, {
            "error": f"run {root.pk} is still active ({root.status_detail})",
            "run": _call_row(root),
        }

    view = _load_run(int(root.pk))
    payload = view.result if view is not None else None
    if payload is None:
        payload = _root_result_json(root)
    if payload is None:
        return False, {
            "error": f"run {root.pk} ended without a result",
            "run": _call_row(root),
        }
    return True, {
        "run_id": root.pk,
        "definition": root.task_definition.name,
        "status": view.status if view is not None else str(root.status_detail),
        "ok": bool(payload.get("ok")),
        "outputs": payload.get("outputs"),
        "output": payload.get("output"),
        "error": payload.get("error"),
        "failed_steps": payload.get("failed_steps") or [],
        "step_counts": payload.get("step_counts") or {},
        "duration_s": payload.get("duration_s"),
        "stdout": payload.get("stdout") or "",
        "stderr": payload.get("stderr") or "",
        "result": payload,
    }


# ---------------------------------------------------------------------------
# validate
# ---------------------------------------------------------------------------

def _validate_action(session: Session, definition: str) -> tuple[bool, dict]:
    info = _find_info(session, definition)
    payload = {
        "id": info.id,
        "path": str(info.folder),
        "kind": info.kind,
        "type": info.type,
        "title": info.title,
        "ok": not info.error,
        "error": info.error,
        "warnings": list(info.warnings),
    }
    return (not info.error), payload


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def _set_workflow_root(session: Session, directory: str) -> tuple[bool, dict]:
    settings = _load_settings(session)
    settings["workflow_root"] = str(directory or "").strip()
    _save_settings(session, settings)
    resolved = _workflow_root(session)
    return True, {
        "workflow_root": settings["workflow_root"],
        "resolved": str(resolved) if resolved is not None else "",
        "settings_path": str(_settings_path(session)),
    }


def _get_workflow_root(session: Session) -> tuple[bool, dict]:
    settings = _load_settings(session)
    resolved = _workflow_root(session)
    return True, {
        "workflow_root": settings.get("workflow_root") or "",
        "resolved": str(resolved) if resolved is not None else "",
        "settings_path": str(_settings_path(session)),
    }


def _settings_path(session: Session) -> Path:
    from runtime.paths import ScopeRef

    workspace = getattr(session, "workspace", None)
    scope = ScopeRef.for_workspace(workspace) if workspace is not None else ScopeRef.user_scope()
    return scope.var_dir() / "workflow-tool" / "settings.json"


def _load_settings(session: Session) -> dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    path = _settings_path(session)
    if path.is_file():
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            settings.update({str(name): item for name, item in stored.items()})
    return settings


def _save_settings(session: Session, settings: dict[str, Any]) -> None:
    path = _settings_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _workflow_root(session: Session) -> Path | None:
    raw = str(_load_settings(session).get("workflow_root") or "").strip()
    if not raw:
        return None
    workspace = getattr(session, "workspace", None)
    workspace_path = getattr(workspace, "path", "") if workspace is not None else ""
    if workspace_path:
        raw = raw.replace("${WORKSPACE_ROOT}", str(workspace_path)).replace(
            "$WORKSPACE_ROOT", str(workspace_path)
        )
    return Path(os.path.expandvars(os.path.expanduser(raw)))


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _roots(session: Session) -> list[Any]:
    """Search roots, most specific first, with ``workflow_root`` on top."""
    from runtime.workflows import catalog

    roots = list(catalog.search_roots(database=True))
    custom = _workflow_root(session)
    if custom is not None:
        roots.insert(
            0,
            catalog.DefinitionRoot(
                key="workflow_root",
                scope="workspace",
                label="workflow_root",
                path=custom,
                editable=True,
            ),
        )
    seen: set[str] = set()
    unique: list[Any] = []
    for root in roots:
        try:
            marker = str(Path(root.path).expanduser().resolve())
        except OSError:
            marker = str(root.path)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(root)
    return unique


def _root_rows(roots: list[Any]) -> list[dict]:
    return [
        {"key": root.key, "scope": root.scope, "label": root.label, "path": str(root.path)}
        for root in roots
    ]


def _resolver(roots: list[Any]):
    from runtime.workflows import registry

    resolvers = [registry.local_resolver(Path(root.path)) for root in roots]

    def resolve(target_id: str):
        for resolver in resolvers:
            found = resolver(target_id)
            if found is not None:
                return found
        return None

    return resolve


def _find_info(session: Session, definition: str):
    from runtime.workflows import catalog, validate
    from runtime.workflows.errors import DefinitionError

    raw = (definition or "").strip()
    if not raw:
        raise DefinitionError("definition is required")
    roots = _roots(session)

    path = Path(raw).expanduser()
    explicit = path.is_absolute() or raw.startswith((".", "~"))
    if explicit:
        folder = path if path.is_dir() else path.parent if path.name in DEFINITION_FILES else None
        if folder is None or not _is_definition_folder(folder):
            raise DefinitionError(f"no task.md / workflow.md at {raw}")
        definition_id = folder.name
        parent = folder.parent
        for root in roots:
            try:
                definition_id = folder.relative_to(Path(root.path)).as_posix()
                parent = Path(root.path)
                break
            except ValueError:
                continue
        root = catalog.DefinitionRoot("path", "workspace", "Path", parent, False)
        return catalog.describe(folder, definition_id, root, resolver=_resolver(roots))

    validate.validate_definition_id(raw)
    return catalog.find(raw, database=True, roots=roots)


def _canonical_id(session: Session, definition: str) -> str:
    """The root-relative id for *definition*, or the raw string if unknown.

    Runs are stored under the canonical id, so accepting a path (or a
    differently-spelled target) here keeps stop/result working for both.
    """
    raw = (definition or "").strip()
    if not raw:
        return ""
    try:
        return _find_info(session, raw).id
    except Exception:  # pylint: disable=broad-exception-caught
        return raw


def _summary(info: Any) -> dict:
    return {
        "id": info.id,
        "kind": info.kind,
        "type": info.type,
        "title": info.title,
        "description": info.description,
        #"scope": info.scope, # not needed
        #"scope_key": info.scope_key,
        #"scope_label": info.scope_label,
        "path": str(info.folder),
        "step_count": info.step_count,
        "error": info.error,
        "warnings": list(info.warnings or []),
        "inputs": [
            {"name": row.get("name"), "type": row.get("type")} for row in info.inputs
        ],
        "outputs": [
            {"name": row.get("name"), "type": row.get("type")} for row in info.outputs
        ],
    }


def _run_modes() -> tuple[str, str]:
    from server.models.enums.task_enums import TaskExecutionMode

    return (str(TaskExecutionMode.WORKFLOW), str(TaskExecutionMode.WORKFLOW_TASK))


def _run_queryset():
    """Workflow run roots: top-level calls in their own run session."""
    from server.models.tasks.agent_task_call import AgentTaskCall

    return AgentTaskCall.objects.filter(
        parent_taskrun__isnull=True,
        task_definition_version__task_execution_mode__in=_run_modes(),
    ).select_related("task_definition", "session", "task_definition_version")


def _active_roots(definition: str) -> list[Any]:
    from server.models.enums.task_enums import TaskCallStatus

    return list(
        _run_queryset()
        .filter(task_definition__name=definition)
        .exclude(status=TaskCallStatus.ENDED)
        .order_by("pk")
    )


def _latest_run(definition: str):
    return _run_queryset().filter(task_definition__name=definition).order_by("-pk").first()


def _runs_of(definition: str, *, limit: int = 10) -> list[Any]:
    return list(
        _run_queryset().filter(task_definition__name=definition).order_by("-pk")[:limit]
    )


def _root_call(run_id: int):
    return _run_queryset().filter(pk=run_id).first()


def _call_row(call: Any) -> dict:
    from server.models.enums.task_enums import TaskCallStatus
    from runtime.workflows.inspect import detail_status

    return {
        "run_id": call.pk,
        "definition": call.task_definition.name if call.task_definition_id else "",
        "status": detail_status(call.status_detail),
        "status_detail": str(call.status_detail),
        "active": call.status != TaskCallStatus.ENDED,
        "created_at": _text(call.created_at),
        "ended_at": _text(call.ended_at),
    }


def _load_run(run_id: int):
    from runtime.workflows.inspect import load_run

    return load_run(int(run_id))


def _run_detail(view: Any) -> dict:
    row = {
        "run_id": view.pk,
        "definition": view.definition_id,
        "kind": view.kind,
        "title": view.title,
        "description": view.description,
        "status": view.status,
        "paused": view.paused,
        "created_at": _text(view.created_at),
        "ended_at": _text(view.ended_at),
        "inputs": view.inputs,
        "outputs": view.outputs,
        "done": view.done,
        "total": view.total,
        "layers": view.layers,
        "result_ok": (view.result or {}).get("ok") if isinstance(view.result, dict) else None,
        "steps": [_step_row(step) for step in view.steps],
    }
    if isinstance(view.result, dict) and view.result.get("error"):
        row["result_error"] = view.result["error"]
    return row


def _step_row(step: Any) -> dict:
    row = {
        "id": step.id,
        "run_id": step.run_id,
        "kind": step.kind,
        "target": step.target,
        "status": step.status,
        "started_at": _text(step.started_at),
    }
    if step.ended_at is not None:
        row["ended_at"] = _text(step.ended_at)
    if step.when:
        row["when"] = step.when
    if step.needs:
        row["needs"] = list(step.needs)
    if step.is_map:
        row["map"] = True
    if step.as_name:
        row["as"] = step.as_name
    if step.error:
        row["error"] = step.error
    if step.is_map:
        row["items"] = [
            {
                "run_id": item.pk,
                "index": item.index,
                "status": item.status,
                **({"error": item.error} if item.error else {}),
            }
            for item in step.items
        ]
    if step.gate is not None:
        row["gate"] = {
            "run_id": step.gate.call_pk,
            "status": step.gate.status,
            "question": step.gate.question,
            "options": step.gate.options,
            "allow_free_text": step.gate.allow_free_text,
            "answered": step.gate.answered,
        }
    return row


def _root_result_json(root: Any) -> dict | None:
    try:
        run = root.taskcall_result_run
    except AttributeError:
        return None
    value = run.result_json if run is not None else None
    return value if isinstance(value, dict) else None


def _merge_inputs(inputs: Any, extra: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if isinstance(inputs, str) and inputs.strip():
        parsed = json.loads(inputs)
        if not isinstance(parsed, dict):
            raise ValueError("inputs must be a JSON object")
        merged.update(parsed)
    elif isinstance(inputs, dict):
        merged.update(inputs)
    elif inputs is not None:
        raise ValueError("inputs must be an object or a JSON object string")
    merged.update(extra)
    return merged


def _is_definition_folder(folder: Path) -> bool:
    return any((Path(folder) / name).is_file() for name in DEFINITION_FILES)


def _text(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
