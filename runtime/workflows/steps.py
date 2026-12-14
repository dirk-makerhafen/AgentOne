"""Compiler: turn a validated workflow graph into a call tree.

The compiler runs inside the root ``WORKFLOW`` run.  It creates one
``workflow_step`` wrapper call per step (in topological order, so references
point at already-created calls) and one ``workflow_collect`` call that gathers
the declared workflow outputs.  The collect call is the root's result, so
auto-await resolves the whole run.

Steps themselves are *not* compiled ahead of time: a wrapper evaluates
``when``, then dispatches its body at run time.  That is what makes ``map``,
conditional steps and joins expressible at all.
"""
from __future__ import annotations

from typing import Any

from runtime.workflows import dispatch, expressions, references, registry
from runtime.workflows.definitions import StepDef, WorkflowDef
from runtime.workflows.errors import DefinitionError

WRAPPER_TASK = "workflow_step"
COLLECT_TASK = "workflow_collect"
GATE_TASK = "workflow_gate"
PARSE_TASK = "workflow_parse"


def helper_version(name: str) -> Any:
    """Pinned version of a global helper task."""
    tdv = registry.internal_task_version(name)
    if tdv is None:
        raise DefinitionError(
            f"workflow helper task {name!r} is not registered; "
            "reload the .agentone manifests"
        )
    return tdv


def dispatch_helper(name: str, *, session: Any, task_id: str, inputs: dict[str, Any], **options: Any):
    return dispatch.dispatch_pinned(
        helper_version(name), session=session, task_id=task_id, inputs=inputs, **options
    )


# ---------------------------------------------------------------------------
# Graph order
# ---------------------------------------------------------------------------

def dependencies(definition: WorkflowDef) -> dict[str, set[str]]:
    """Step id → ids it must wait for (data references and ``needs``)."""
    edges: dict[str, set[str]] = {step.id: set(step.needs) for step in definition.steps}
    for step in definition.steps:
        for value in step.inputs.values():
            for expression in references.template_references(value):
                try:
                    ref = references.parse_reference(expression)
                except references.ReferenceError:
                    continue
                if ref.kind == "step":
                    edges[step.id].add(ref.step_id)
        if step.map_template:
            ref = references.parse_reference(
                references.single_expression(step.map_template, "map")
            )
            if ref.kind == "step":
                edges[step.id].add(ref.step_id)
        if step.when:
            inner = references.single_expression(step.when, "when")
            for path_name in expressions.references(inner):
                if path_name.startswith("steps."):
                    edges[step.id].add(path_name.split(".")[1])
    return edges


def topological_order(definition: WorkflowDef) -> list[StepDef]:
    """Steps ordered so every referenced step comes first."""
    edges = dependencies(definition)
    by_id = {step.id: step for step in definition.steps}
    ordered: list[StepDef] = []
    remaining = [step.id for step in definition.steps]
    while remaining:
        ready = [sid for sid in remaining if not (edges[sid] & set(remaining))]
        if not ready:
            # Cycles are rejected by validation; be defensive rather than loop.
            ready = [remaining[0]]
        for sid in ready:
            ordered.append(by_id[sid])
            remaining.remove(sid)
    return ordered


# ---------------------------------------------------------------------------
# Wrapper / collect payloads
# ---------------------------------------------------------------------------

def reference_path(ref: references.Reference) -> list[str]:
    if ref.kind != "step":
        return []
    if ref.single_output:
        return ["output"]
    return ["outputs", ref.output_name or ""]


def _ref_entry(call: Any, path: list[str]) -> dict[str, Any]:
    return {"call": call, "path": path}


def step_spec(step: StepDef) -> dict[str, Any]:
    map_expr = (
        references.single_expression(step.map_template, "map")
        if step.map_template
        else None
    )
    return {
        "id": step.id,
        "kind": step.kind,
        "target": step.target,
        "map": step.is_map,
        "map_expr": map_expr,
        "as": step.as_name,
        "concurrency": step.concurrency,
        "when": step.when,
        "retry": {"attempts": step.retry.attempts, "delay": step.retry.delay},
        "on_error": step.on_error,
        "timeout": step.timeout,
        "single_output": step.single_output,
        "output_type": step.output_type,
        "outputs": dict(step.output_types),
        "gate": (
            {
                "title": step.gate.title,
                "instructions": step.gate.instructions,
                "allow_free_text": step.gate.allow_free_text,
                "actions": [
                    {"id": action.id, "label": action.label, "description": action.description}
                    for action in step.gate.actions
                ],
            }
            if step.gate is not None
            else None
        ),
    }


def build_wrapper_kwargs(
    definition: WorkflowDef,
    step: StepDef,
    calls: dict[str, Any],
    *,
    tdv_pk: int | None,
    workflow_inputs: dict[str, Any],
    workspace_root: str,
    workflow_dir: str,
    step_tdvs: dict[str, Any] | None = None,
    run_owner: int | None = None,
) -> dict[str, Any]:
    """Build the ``workflow_step`` call arguments for *step*.

    Every ``{{ steps.<id>... }}`` reference becomes an argument reference to
    that step's wrapper call, which both creates the dependency edge and
    delivers the resolved value at run time.
    """
    refs: dict[str, dict[str, Any]] = {}

    def collect(value: Any) -> None:
        for expression in references.template_references(value):
            try:
                ref = references.parse_reference(expression)
            except references.ReferenceError:
                continue
            if ref.kind != "step":
                continue
            refs[expression] = _ref_entry(calls[ref.step_id], reference_path(ref))

    for value in step.inputs.values():
        collect(value)
    if step.map_template:
        collect(step.map_template)
    if step.when:
        inner = references.single_expression(step.when, "when")
        for path_name in expressions.references(inner):
            if not path_name.startswith("steps."):
                continue
            refs[path_name] = _ref_entry(
                calls[path_name.split(".")[1]], _path_for_expression(path_name)
            )

    needs = [_ref_entry(calls[need], []) for need in step.needs]

    scope: dict[str, Any] = {
        "inputs": workflow_inputs,
        "workspace_root": workspace_root,
        "workflow_dir": workflow_dir,
        "workflow_id": definition.id,
    }
    if run_owner is not None:
        # Scopes this wrapper (and the body it dispatches) to one root
        # execution: re-compiling the same run resumes these calls, a
        # new run creates fresh ones.
        scope[dispatch.RUN_KEY] = int(run_owner)
    if step_tdvs:
        # Forward the whole pin map (absolute id -> tdv pk) so a nested
        # workflow call can pin *its* steps when it compiles.  Without
        # this only the top workflow's steps resolve at run time.
        scope["step_tdvs"] = {str(k): int(v) for k, v in step_tdvs.items()}

    return {
        "step": step_spec(step),
        "inputs": step.inputs,
        "refs": refs,
        "scope": scope,
        "target_tdv_pk": tdv_pk,
        "__needs__": needs,
    }


def _path_for_expression(expression: str) -> list[str]:
    ref = references.parse_reference(expression)
    return reference_path(ref)


def build_collect_kwargs(
    definition: WorkflowDef,
    calls: dict[str, Any],
    *,
    workflow_inputs: dict[str, Any],
    workspace_root: str,
) -> dict[str, Any]:
    steps = [
        {
            "id": step.id,
            "kind": step.kind,
            "pk": calls[step.id].pk,
            "on_error": step.on_error,
            "value": _ref_entry(calls[step.id], []),
        }
        for step in definition.steps
    ]
    outputs: list[dict[str, Any]] = []
    for name, binding in definition.outputs.items():
        expression = references.single_expression(binding.from_expr, f"output {name!r}")
        ref = references.parse_reference(expression)
        if ref.kind == "step":
            outputs.append(
                {
                    "name": name,
                    "type": binding.type,
                    "step": ref.step_id,
                    "value": _ref_entry(calls[ref.step_id], reference_path(ref)),
                }
            )
        else:
            outputs.append(
                {
                    "name": name,
                    "type": binding.type,
                    "step": None,
                    "value": workflow_inputs.get(ref.name),
                }
            )
    return {
        "workflow": {
            "id": definition.id,
            "outputs": [{"name": name, "type": b.type} for name, b in definition.outputs.items()],
        },
        "steps": steps,
        "outputs": outputs,
        "workspace_root": workspace_root,
        "__on_ref_failure__": "wait",
    }


def compile_workflow(
    definition: WorkflowDef,
    *,
    session: Any,
    step_tdvs: dict[str, int],
    workflow_inputs: dict[str, Any],
    workspace_root: str,
    workflow_dir: str,
    run_owner: int | None = None,
):
    """Create every wrapper call plus the collect call; return the collect.

    ``run_owner`` is the pk of the call executing this workflow; it scopes
    wrapper reuse to that single execution (see ``dispatch.RUN_KEY``).
    """
    calls: dict[str, Any] = {}
    for step in topological_order(definition):
        kwargs = build_wrapper_kwargs(
            definition,
            step,
            calls,
            # Pins are keyed by absolute definition id (canonicalised by
            # validation); fall back to the step id for pins minted
            # before that scheme (in-flight calls).
            tdv_pk=step_tdvs.get(step.target or "") or step_tdvs.get(step.id),
            workflow_inputs=workflow_inputs,
            workspace_root=workspace_root,
            workflow_dir=workflow_dir,
            step_tdvs=step_tdvs,
            run_owner=run_owner,
        )
        calls[step.id] = dispatch_helper(
            WRAPPER_TASK,
            session=session,
            task_id=f"{WRAPPER_TASK}:{definition.id}:{step.id}",
            inputs=kwargs,
            # ``on_error: continue`` must tolerate *any* count of failed
            # prerequisites (100% error rate), not a fixed number.
            max_subtask_error_rate=100 if step.on_error == "continue" else 0,
        )

    collect_kwargs = build_collect_kwargs(
        definition, calls, workflow_inputs=workflow_inputs, workspace_root=workspace_root
    )
    if run_owner is not None:
        collect_kwargs[dispatch.RUN_KEY] = int(run_owner)
    return dispatch_helper(
        COLLECT_TASK,
        session=session,
        task_id=f"{COLLECT_TASK}:{definition.id}",
        inputs=collect_kwargs,
    )
