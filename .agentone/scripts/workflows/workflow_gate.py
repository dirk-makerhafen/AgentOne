"""Internal human gate: parked at ``HALTED_APPROVAL`` until a human decides.

The scheduler's question gate check parks this call (like ``ask_user``) when it
has not run yet.  The question card merges the answer into the call arguments,
the call is approved, and this task then maps the chosen label to the declared
action id:

``{"decision": <action id> | None, "comment": <free text>}``

It returns a full ``TaskResult``-shaped dict so gate steps look like every
other step to downstream references.

Not LLM-callable.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows.gates import normalize_decision
from runtime.workflows.results import TaskResult, fail_payload

GATE_TASK_NAME = "workflow_gate"


def workflow_gate(
    _session: Session,
    step_id: str,
    questions: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    allow_free_text: bool = False,
    answers: dict[str, Any] | None = None,
    workflow_id: str = "",
    workspace_root: str = "",
    **reserved: Any,
) -> dict[str, Any]:
    """Map the recorded answer to ``decision``/``comment``."""
    if not answers:
        result = TaskResult.failed(
            task=step_id,
            type="gate",
            error="no decision was recorded for this gate",
        )
        return fail_payload(result, result.error or "gate not answered")

    decision = normalize_decision(
        questions,
        actions,
        answers,
        allow_free_text=allow_free_text,
    )
    result = TaskResult(
        task=step_id,
        type="gate",
        ok=True,
        outputs={"decision": decision["decision"], "comment": decision["comment"]},
    )
    return result.to_dict()
