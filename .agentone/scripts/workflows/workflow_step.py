"""Internal step wrapper: evaluate ``when``, then dispatch the body.

Every workflow step compiles to one call of this task.  The wrapper receives
the *already resolved* upstream values (the scheduler resolved every
``{{ steps.x... }}`` reference before the wrapper ran), renders its inputs,
and returns:

* an :class:`AgentTaskCall` (or a list of them for ``map``) — the body work,
* ``{"__workflow_skip__": True}`` when ``when`` is false or an upstream step
  was skipped/tolerated-failed.

Not LLM-callable.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows import dispatch, expressions, gates, references, steps
from runtime.workflows.results import SKIP_SENTINEL, extract, fail_payload

#: Reserved argument carrying ``needs`` edges; ignored here.
_NEEDS = "__needs__"


def workflow_step(
    _session: Session,
    step: dict[str, Any],
    inputs: dict[str, Any],
    refs: dict[str, Any],
    scope: dict[str, Any],
    target_tdv_pk: int | None = None,
    **reserved: Any,
) -> Any:
    """Run one step: skip check, condition, then dispatch."""
    reserved.pop(_NEEDS, None)
    lookup = _make_lookup(refs, scope)

    skip_reason = _upstream_skip(refs)
    if skip_reason:
        return {SKIP_SENTINEL: True, "__workflow_skip_reason__": skip_reason}

    if step.get("when"):
        expression = references.single_expression(step["when"], "when")
        if not expressions.evaluate(expression, lookup):
            return {SKIP_SENTINEL: True, "__workflow_skip_reason__": "when is false"}

    if step["kind"] == "gate":
        return _dispatch_gate(_session, step, inputs, lookup, scope)

    rendered = references.render(inputs, lookup)
    rendered = rendered if isinstance(rendered, dict) else {}

    if step.get("map"):
        return _dispatch_map(
            _session, step, inputs, lookup, refs, scope, target_tdv_pk
        )

    tdv = _task_version(target_tdv_pk)
    options = _instance_options(step)
    return dispatch.dispatch_pinned(
        tdv,
        session=_session,
        task_id=f"workflow:{step['target']}:{step['id']}",
        inputs=_dispatch_inputs(rendered, scope),
        instance_options=options,
        timeout=step.get("timeout"),
    )


# ---------------------------------------------------------------------------
# map
# ---------------------------------------------------------------------------

def _dispatch_map(
    _session: Session,
    step: dict[str, Any],
    inputs: dict[str, Any],
    lookup: Any,
    refs: dict[str, Any],
    scope: dict[str, Any],
    target_tdv_pk: Any,
) -> Any:
    expression = step.get("map_expr") or ""
    value = lookup(expression)
    if value is None:
        return {SKIP_SENTINEL: True, "__workflow_skip_reason__": "map value is missing"}
    if not isinstance(value, list):
        return fail_payload(
            {
                "task": step.get("target") or step["id"],
                "type": "map",
                "ok": False,
                "outputs": {},
                "error": f"map expects a list, got {type(value).__name__}",
            },
            f"map expects a list, got {type(value).__name__}",
        )

    tdv = _task_version(target_tdv_pk)
    element_name = step.get("as") or ""
    # Every item is a call on ONE shared instance, keyed by this map step.
    # ``limit_per_instance_parallel_runs`` then governs the whole batch: the
    # scheduler admits at most ``concurrency`` runs per instance.  Without a
    # shared instance each item gets its own instance and the limit never
    # applies (there is only ever one run per item instance).
    instance_key = {
        "__workflow_map__": (
            f"{scope.get('workflow_id') or ''}:{step['id']}"
            f":{scope.get(dispatch.RUN_KEY) or ''}"
        )
    }
    calls = []
    for index, element in enumerate(value):
        # Per-item inputs must resolve the full reference set, not just the
        # map element: ``{{ steps.build.outputs.since }}`` and friends live
        # in ``refs`` (see _make_lookup), while ``inputs.*`` comes from
        # scope.  Rendering with empty refs silently nulls every step
        # reference that is not the map source itself.
        item_lookup = _make_lookup(refs, scope, element_name=element_name, element=element)
        item_inputs = references.render(inputs, item_lookup)
        item_inputs = item_inputs if isinstance(item_inputs, dict) else {}
        calls.append(
            dispatch.dispatch_pinned(
                tdv,
                session=_session,
                task_id=f"workflow:{step['target']}:{step['id']}[{index}]",
                inputs=_dispatch_inputs(item_inputs, scope),
                instance_options=_instance_options(step),
                instance_key=instance_key,
                timeout=step.get("timeout"),
            )
        )
    # An empty list is a successful step with an empty result, not a skip.
    return calls


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------

def _dispatch_gate(
    _session: Session,
    step: dict[str, Any],
    inputs: dict[str, Any],
    lookup: Any,
    scope: dict[str, Any],
) -> Any:
    gate = step.get("gate") or {}
    rendered_inputs = references.render(inputs, lookup)
    rendered_inputs = rendered_inputs if isinstance(rendered_inputs, dict) else {}

    def gate_lookup(expression: str) -> Any:
        if expression.startswith("inputs."):
            return rendered_inputs.get(expression.split(".", 1)[1])
        return scope.get(expression)

    from runtime.workflows.definitions import GateAction, GateDef

    definition = GateDef(
        title=str(gate.get("title") or ""),
        instructions=str(gate.get("instructions") or ""),
        actions=tuple(
            GateAction(
                id=str(action.get("id") or ""),
                label=str(action.get("label") or ""),
                description=str(action.get("description") or ""),
            )
            for action in gate.get("actions") or []
        ),
        allow_free_text=bool(gate.get("allow_free_text")),
    )
    title = str(references.render(definition.title, gate_lookup) or "")
    instructions = str(references.render(definition.instructions, gate_lookup) or "")
    kwargs = gates.gate_call_kwargs(definition, title, instructions, step_id=step["id"])
    kwargs["workflow_id"] = scope.get("workflow_id") or ""
    kwargs["workspace_root"] = scope.get("workspace_root") or ""
    if scope.get(dispatch.RUN_KEY) is not None:
        # A gate must be asked again on every fresh run.
        kwargs[dispatch.RUN_KEY] = scope[dispatch.RUN_KEY]

    return steps.dispatch_helper(
        steps.GATE_TASK,
        session=_session,
        task_id=f"workflow_gate:{scope.get('workflow_id') or ''}:{step['id']}",
        inputs=kwargs,
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _dispatch_inputs(rendered: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
    """Call inputs for a step body, forwarding the pin map for nested workflows."""
    inputs = {**rendered, dispatch.WORKSPACE_ROOT_KEY: scope["workspace_root"]}
    if scope.get("step_tdvs"):
        inputs[dispatch.STEP_TDV_KEY] = scope["step_tdvs"]
    if scope.get(dispatch.RUN_KEY) is not None:
        # Scope the body call to this root execution so a fresh run does
        # not reuse the previous run's body calls.  A nested workflow
        # re-scopes its own steps to its own call pk when it compiles.
        inputs[dispatch.RUN_KEY] = scope[dispatch.RUN_KEY]
    return inputs


def _task_version(tdv_pk: Any) -> Any:
    from server.models.tasks.task_definition_version import TaskDefinitionVersion

    if not tdv_pk:
        raise ValueError("workflow step has no pinned task version")
    return TaskDefinitionVersion.objects.cached_get(pk=int(tdv_pk))


def _instance_options(step: dict[str, Any]) -> dict[str, Any]:
    retry = step.get("retry") or {}
    attempts = int(retry.get("attempts") or 1)
    return {
        "max_retries": max(0, attempts - 1),
        "retry_delay": max(0, int(retry.get("delay") or 0)),
        "limit_per_instance_parallel_runs": max(1, int(step.get("concurrency") or 1)),
    }


def _upstream_skip(refs: dict[str, Any]) -> str:
    """Skip when an upstream step produced nothing or a failed result."""
    for expression, entry in (refs or {}).items():
        value = entry.get("call") if isinstance(entry, dict) else None
        if value is None:
            return f"upstream {expression} did not produce a value"
        if isinstance(value, dict) and value.get("ok") is False:
            return f"upstream {expression} failed"
        if isinstance(value, list) and any(
            isinstance(item, dict) and item.get("ok") is False for item in value
        ):
            return f"upstream {expression} failed"
    return ""


def _make_lookup(
    refs: dict[str, Any],
    scope: dict[str, Any],
    *,
    element_name: str = "",
    element: Any = None,
) -> Any:
    def lookup(expression: str) -> Any:
        entry = (refs or {}).get(expression)
        if isinstance(entry, dict) and "call" in entry:
            return extract(entry.get("call"), entry.get("path") or [])
        if expression.startswith("inputs."):
            return (scope.get("inputs") or {}).get(expression.split(".", 1)[1])
        if element_name and expression == element_name:
            return element
        if expression in scope:
            return scope[expression]
        return None

    return lookup
