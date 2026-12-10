"""Internal collect stage: gather the declared workflow outputs.

The call is created with ``__on_ref_failure__="wait"``, so a failed or skipped
step never cancels it — the key is present with value ``null`` instead, and
``failed_steps``/``step_counts`` explain what happened.

Not LLM-callable.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows.results import (
    TaskResult,
    extract,
    fail_payload,
    is_task_result,
)
from runtime.workflows.types import TypeMismatch, coerce


def workflow_collect(
    _session: Session,
    workflow: dict[str, Any],
    steps: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    workspace_root: str = "",
    **reserved: Any,
) -> dict[str, Any]:
    """Classify steps and build the workflow result."""
    from server.models.tasks.agent_task_call import AgentTaskCall

    outcomes: dict[str, str] = {}
    tolerated: set[str] = set()
    for entry in steps:
        call = AgentTaskCall.objects.filter(pk=entry.get("pk")).first()
        detail = str(call.status_detail) if call is not None else "ENDED_FAILURE_EXCEPTION"
        outcome = _outcome(detail)
        value = entry.get("value")
        if isinstance(value, dict) and "call" in value:
            value = extract(value.get("call"), value.get("path") or [])
        if outcome == "succeeded" and is_task_result(value) and value.get("ok") is False:
            outcome = "failed"
            if str(entry.get("on_error") or "fail") == "continue":
                tolerated.add(str(entry.get("id")))
        outcomes[str(entry.get("id"))] = outcome

    counts = {key: 0 for key in ("succeeded", "failed", "skipped", "cancelled")}
    for outcome in outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    failed_steps = [step_id for step_id, outcome in outcomes.items() if outcome == "failed"]
    cancelled = [step_id for step_id, outcome in outcomes.items() if outcome == "cancelled"]
    blocking = [step_id for step_id in failed_steps if step_id not in tolerated]
    ok = not blocking and not cancelled

    values: dict[str, Any] = {}
    errors: list[str] = []
    for spec in outputs:
        name = str(spec.get("name") or "")
        type_name = str(spec.get("type") or "json")
        source_step = spec.get("step")
        if source_step and outcomes.get(str(source_step)) != "succeeded":
            # A skipped/failed/cancelled branch yields ``null``, never a
            # partial list or a missing key.
            values[name] = None
            continue
        raw_value = spec.get("value")
        if isinstance(raw_value, dict) and "call" in raw_value:
            resolved = raw_value.get("call")
            if is_task_result(resolved) and resolved.get("ok") is False:
                resolved = None
            value = extract(resolved, raw_value.get("path") or [])
        else:
            value = raw_value
        if value is None:
            values[name] = None
            continue
        try:
            values[name] = _coerce_output(value, type_name)
        except (TypeMismatch, TypeError, ValueError) as exc:
            values[name] = None
            errors.append(f"output {name!r}: {exc}")

    result = TaskResult(
        task=str(workflow.get("id") or ""),
        type="workflow",
        ok=ok and not errors,
        outputs=values,
        stdout="",
        stderr="",
        error="; ".join(errors) or None,
        failed_steps=failed_steps,
        step_counts=counts,
    )
    payload = result.to_dict()
    if len(outputs) == 1:
        payload["output"] = payload["outputs"].get(str(outputs[0].get("name") or ""))
    if not result.ok:
        detail = result.error or (
            "workflow failed: " + ", ".join(failed_steps + cancelled)
        )
        return fail_payload(payload, detail)
    return payload


def _outcome(detail: str) -> str:
    if detail == "ENDED_SUCCESS":
        return "succeeded"
    if detail == "ENDED_SKIPPED":
        return "skipped"
    if detail in ("ENDED_CANCELLED", "ENDED_STOPPED"):
        return "cancelled"
    return "failed"


def _coerce_output(value: Any, type_name: str) -> Any:
    return coerce(value, type_name)
