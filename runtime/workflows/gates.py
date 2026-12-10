"""Human gates: ask_user payload building and decision normalisation.

A gate is an ordinary call parked at ``HALTED_APPROVAL`` by the question gate
check in the scheduler.  The answers arrive as call arguments (the question
card merges them), the gate task then runs and maps the chosen label back to
the declared action id.
"""
from __future__ import annotations

from typing import Any

from runtime.workflows.definitions import GateDef


def gate_question(
    gate: GateDef, title: str, instructions: str
) -> dict[str, Any]:
    """Build the single ``ask_user``-shaped question of a gate."""
    text = instructions.strip() or gate.title or title
    if title.strip() and title.strip() not in text:
        text = f"{title.strip()}\n\n{text}"
    header = (gate.title or title or "Gate").strip()[:12]
    return {
        "question": text.strip(),
        "header": header,
        "options": [
            {"label": action.label, "description": action.description}
            for action in gate.actions
        ],
        "multiSelect": False,
    }


def gate_call_kwargs(
    gate: GateDef, title: str, instructions: str, *, step_id: str
) -> dict[str, Any]:
    """Arguments for the ``workflow_gate`` call."""
    question = gate_question(gate, title, instructions)
    return {
        "step_id": step_id,
        "questions": [question],
        "actions": [
            {"id": action.id, "label": action.label} for action in gate.actions
        ],
        "allow_free_text": bool(gate.allow_free_text),
    }


def normalize_decision(
    questions: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    answers: Any,
    *,
    allow_free_text: bool,
) -> dict[str, Any]:
    """Map a user answer to ``{decision, comment}``.

    The answer is the option *label*; the decision is the action *id*.  A
    free-text answer sets ``decision: null`` and ``comment`` to the text.
    """
    question_text = questions[0]["question"] if questions else ""
    raw = (answers or {}).get(question_text)
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    text = str(raw or "").strip()
    if not text:
        return {"decision": None, "comment": ""}
    by_label = {str(action["label"]).strip(): str(action["id"]) for action in actions}
    if text in by_label:
        return {"decision": by_label[text], "comment": ""}
    lowered = {label.lower(): action_id for label, action_id in by_label.items()}
    if text.lower() in lowered:
        return {"decision": lowered[text.lower()], "comment": ""}
    if not allow_free_text:
        return {"decision": None, "comment": text}
    return {"decision": None, "comment": text}
