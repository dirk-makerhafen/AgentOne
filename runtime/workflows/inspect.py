"""Read model of one workflow run, built from its call tree.

The tree is the engine's own: the root call, one ``workflow_step`` wrapper per
step (its direct children are the step's body calls, or the gate call), and
below each body the ``workflow_parse`` call that holds the typed result.  A
``map`` step has one body per item.  Everything here is read-only.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from runtime.observable_queries.flows import FlowObservables
from runtime.workflows.runs import RESERVED_ARGUMENTS

WRAPPER = "workflow_step"
PARSE = "workflow_parse"
COLLECT = "workflow_collect"
GATE = "workflow_gate"

#: Normalised step/run status → UI meaning.  Keys are ``TaskCallStatusDetail``.
_DETAIL_STATUS = {
    "ENDED_SUCCESS": "done",
    "ENDED_SKIPPED": "skipped",
    "ENDED_FAILURE_EXCEPTION": "failed",
    "ENDED_FAILURE_LOGIC": "failed",
    "ENDED_CANCELLED": "stopped",
    "ENDED_STOPPED": "stopped",
    "HALTED_APPROVAL": "waiting",
    "HALTED_PAUSED": "paused",
    "ACTIVE_RUNNING": "running",
    "WAITING_SUBTASKS_OR_HOOKS": "running",
    "ACTIVE_QUEUED": "queued",
    "WAITING_QUEUE": "queued",
    "WAITING_RATELIMIT": "queued",
    "WAITING_RETRY": "queued",
    "WAITING_DEPENDENCY": "pending",
    "NEW": "pending",
}
ENDED = ("done", "skipped", "failed", "stopped")
_LIVE_PRIORITY = ("waiting", "paused", "running", "queued", "pending")


def detail_status(detail: Any) -> str:
    """UI status of a ``TaskCallStatusDetail`` value."""
    return _DETAIL_STATUS.get(str(detail), "pending")


def status_of(call) -> str:
    return detail_status(call.status_detail)


@dataclass
class ItemView:
    pk: int
    index: int
    status: str
    result: dict[str, Any] | None
    error: str | None


@dataclass
class GateView:
    call_pk: int
    status: str
    question: str
    options: list[dict[str, str]]
    allow_free_text: bool
    answered: bool


@dataclass
class StepView:
    id: str
    kind: str  # "task" | "workflow" | "gate"
    target: str
    status: str
    when: str | None
    needs: list[str]
    is_map: bool
    as_name: str | None
    items: list[ItemView] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    child_session_pk: int | None = None
    gate: GateView | None = None
    started_at: Any = None
    ended_at: Any = None


@dataclass
class RunView:
    pk: int
    definition_id: str
    kind: str  # "task" | "workflow"
    status: str
    paused: bool
    session_pk: int
    created_at: Any
    ended_at: Any
    inputs: dict[str, Any]
    steps: list[StepView]
    layers: list[list[str]]
    result: dict[str, Any] | None
    done: int = 0
    total: int = 0
    title: str = ""
    description: str = ""
    outputs: dict[str, str] = field(default_factory=dict)


def _result_of(call, children: dict[int, list]) -> dict[str, Any] | None:
    """The typed ``TaskResult`` a body or run call resolved to, if any."""
    name = call.task_definition.name if call.task_definition_id else ""
    if name == PARSE:
        return _result_json(call)
    if name == GATE:
        return _result_json(call)
    if name == COLLECT:
        return _result_json(call)
    for child in children.get(call.pk, []):
        if child.task_definition_id and child.task_definition.name in (PARSE, COLLECT):
            return _result_json(child)
    return None


def _result_json(call) -> dict[str, Any] | None:
    run = call.taskcall_result_run
    value = run.result_json if run is not None else None
    return value if isinstance(value, dict) and "ok" in value else None


def _error_of(result: dict[str, Any] | None, call) -> str | None:
    if result and result.get("error"):
        return str(result["error"])
    if status_of(call) == "failed":
        return "failed"
    return None


def _gate_view(call) -> GateView:
    from runtime.user_questions import normalize_questions

    args = call.carguments_json or {}
    questions = normalize_questions(args.get("questions"), gate=True)
    first = questions[0] if questions else {"question": "", "options": []}
    return GateView(
        call_pk=call.pk,
        status=status_of(call),
        question=first["question"],
        options=[{"label": o["label"], "description": o["description"]} for o in first["options"]],
        allow_free_text=bool(args.get("allow_free_text", False)),
        answered=bool(args.get("answers")),
    )


def _step_status(wrapper, bodies: list) -> str:
    own = status_of(wrapper)
    if own in ENDED:
        if own == "done" and any(status_of(body) == "failed" for body in bodies):
            return "failed"
        return own
    live = {status_of(body) for body in bodies} | {own}
    for candidate in _LIVE_PRIORITY:
        if candidate in live:
            return candidate
    return own


def _steps(root, children: dict[int, list]) -> list[StepView]:
    steps: list[StepView] = []
    for wrapper in children.get(root.pk, []):
        if not wrapper.task_definition_id or wrapper.task_definition.name != WRAPPER:
            continue
        spec = (wrapper.carguments_json or {}).get("step") or {}
        bodies = sorted(children.get(wrapper.pk, []), key=lambda c: (c.created_at, c.pk))
        kind = str(spec.get("kind") or "task")
        is_map = bool(spec.get("map"))
        view = StepView(
            id=str(spec.get("id") or wrapper.pk),
            kind=kind,
            target=str(spec.get("target") or ""),
            status=_step_status(wrapper, bodies),
            when=spec.get("when"),
            needs=[],
            is_map=is_map,
            as_name=spec.get("as"),
            started_at=wrapper.created_at,
            ended_at=wrapper.ended_at,
        )
        if kind == "gate":
            if bodies:
                view.gate = _gate_view(bodies[0])
        else:
            for index, body in enumerate(bodies):
                item_result = _result_of(body, children)
                if is_map:
                    view.items.append(
                        ItemView(
                            pk=body.pk,
                            index=index,
                            status=status_of(body),
                            result=item_result,
                            error=_error_of(item_result, body),
                        )
                    )
                elif view.result is None:
                    view.result = item_result
                    view.error = _error_of(item_result, body)
                    view.child_session_pk = _child_session(body, children)
            if is_map:
                view.result = _map_result(view.items)
                if view.items and any(item.status == "failed" for item in view.items):
                    view.status = "failed"
                if not bodies and view.status == "done":
                    view.result = {"ok": True, "outputs": {"result": []}}
        steps.append(view)
    return steps


def _child_session(body, children: dict[int, list]) -> int | None:
    for call in [body, *children.get(body.pk, [])]:
        pk = (call.carguments_json or {}).get("child_session_pk")
        if pk:
            return int(pk)
    return None


def _map_result(items: list[ItemView]) -> dict[str, Any] | None:
    if not items:
        return None
    return {
        "ok": all(item.status == "done" for item in items),
        "outputs": {"result": [(item.result or {}).get("output") for item in items]},
    }


def _run_status(root, paused: bool, calls: list) -> str:
    if status_of(root) in ENDED:
        return status_of(root)
    if paused:
        return "paused"
    live = {status_of(call) for call in calls if call.pk != root.pk}
    for candidate in _LIVE_PRIORITY:
        if candidate in live:
            return candidate
    return status_of(root)


def _snapshot_definition(root):
    """The definition as it was registered for this run (None if unavailable)."""
    from runtime.runtime_folder import RuntimeFolder
    from runtime.workflows.parser import load_definition

    tdv = root.task_definition_version
    try:
        folder = Path(RuntimeFolder(tdv).ensure_folder())
        definition = load_definition(folder)
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    definition.id = root.task_definition.name
    return definition


def _layers(definition, steps: list[StepView]) -> list[list[str]]:
    from runtime.workflows.catalog import graph_layers
    from runtime.workflows.definitions import WorkflowDef

    if isinstance(definition, WorkflowDef):
        known = {step.id for step in steps}
        return [[sid for sid in layer if sid in known] for layer in graph_layers(definition)]
    return [[step.id] for step in steps]


def load_run(root_pk: int) -> RunView | None:
    """Everything the run inspector shows, or ``None`` when the run is gone."""
    observed = FlowObservables().run_calls(root_pk).rows
    if not observed:
        return None
    root = next((call for call in observed if call.pk == root_pk), None)
    if root is None:
        return None

    children: dict[int, list] = defaultdict(list)
    for call in observed:
        if call.pk == root_pk or call.parent_taskrun_id is None:
            continue
        children[call.parent_taskrun.agent_task_call_id].append(call)
    for kids in children.values():
        kids.sort(key=lambda c: (c.created_at, c.pk))

    paused = bool(root.session.is_paused)
    definition = _snapshot_definition(root)
    steps = _steps(root, children)
    collect = next((c for c in children.get(root_pk, []) if c.task_definition.name in (COLLECT, PARSE)), None)
    result = _result_json(collect) if collect is not None else None

    layers = _layers(definition, steps) if definition is not None else [[s.id] for s in steps]
    if definition is not None:
        known = {step.id for step in steps}
        for step in steps:
            step.needs = [sid for sid in _dependency_ids(definition, step.id) if sid in known]

    return RunView(
        pk=root.pk,
        definition_id=root.task_definition.name,
        kind="workflow" if root.task_definition_version.task_execution_mode == "WORKFLOW" else "task",
        status=_run_status(root, paused, observed),
        paused=paused,
        session_pk=root.session_id,
        created_at=root.created_at,
        ended_at=root.ended_at,
        inputs={k: v for k, v in (root.carguments_json or {}).items() if k not in RESERVED_ARGUMENTS},
        steps=steps,
        layers=layers,
        result=result,
        done=sum(1 for step in steps if step.status in ENDED),
        total=len(steps),
        title=(definition.title if definition else "") or root.task_definition.name,
        description=(definition.description if definition else "") or "",
        outputs=_outputs_of(definition),
    )


def _dependency_ids(definition, step_id: str) -> list[str]:
    from runtime.workflows.steps import dependencies

    return sorted(dependencies(definition).get(step_id, ()))


def _outputs_of(definition) -> dict[str, str]:
    from runtime.workflows.definitions import WorkflowDef

    if isinstance(definition, WorkflowDef):
        return {name: binding.type for name, binding in definition.outputs.items()}
    return {}
