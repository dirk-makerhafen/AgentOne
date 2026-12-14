"""Internal parse stage: coerce a body result into the declared outputs.

It runs after the body (prompt/agent) or as the only stage (script) and always
returns a JSON-safe :class:`runtime.workflows.results.TaskResult` dict.  On an
unusable result it attaches the failure sentinel so the run ends ``FAILURE``
while keeping the full result in ``result_json``.

Not LLM-callable.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows.results import (
    TaskResult,
    agent_text,
    fail_payload,
    latest_session_message,
    raw_error,
    raw_text,
    session_end_reason,
)
from runtime.workflows.types import TypeMismatch, parse_named, parse_single


def workflow_parse(
    _session: Session,
    task: str,
    type: str,
    output: str | None = None,
    outputs: dict[str, str] | None = None,
    source: Any = None,
    raw: Any = None,
    ok: bool = True,
    error: str | None = None,
    stdout: str = "",
    stderr: str = "",
    duration_s: float = 0.0,
    child_session_pk: int | None = None,
    **reserved: Any,
) -> dict[str, Any]:
    """Coerce *source*/*raw* into the declared outputs."""
    text = raw_text(raw) if raw is not None else ""
    body_ok = bool(ok)
    body_error = error

    if source is not None:
        source_error = raw_error(source)
        if source_error:
            body_ok = False
            body_error = body_error or source_error
        if child_session_pk:
            message = latest_session_message(int(child_session_pk))
            text = agent_text(message) or text or raw_text(source)
        else:
            text = raw_text(source) or text

    if not body_ok:
        result = TaskResult.failed(
            task=task,
            type=type,
            error=body_error or "body failed",
            stdout=stdout or text,
            stderr=stderr,
            duration_s=duration_s,
        )
        return fail_payload(result, result.error or "body failed")

    if not text.strip():
        # An agent child that hit its turn limit without a final_result
        # did not "return nothing" — it ran out of turns.  Name that
        # (and the child session) so the failure is diagnosable and a
        # step ``retry`` can be targeted at it, instead of surfacing as
        # a generic empty result.  It still fails: inventing an output
        # for a step whose agent never reported one would corrupt the
        # downstream values that consume it.
        end_reason = session_end_reason(int(child_session_pk)) if child_session_pk else ""
        if end_reason == "max_turns_reached":
            error = (
                "agent exhausted its turn limit without calling final_result "
                f"(child session {child_session_pk} ended: max_turns_reached)"
            )
        elif end_reason:
            error = (
                "the body returned nothing "
                f"(child session {child_session_pk} ended: {end_reason})"
            )
        else:
            error = "the body returned nothing"
        result = TaskResult.failed(
            task=task,
            type=type,
            error=error,
            stdout=stdout,
            stderr=stderr,
            duration_s=duration_s,
        )
        return fail_payload(result, result.error or "empty result")

    named = dict(outputs or {})
    try:
        if named:
            values = parse_named(text, named)
        elif output:
            values = {"result": parse_single(text, output)}
        else:
            values = {}
    except (TypeMismatch, ValueError) as exc:
        result = TaskResult.failed(
            task=task,
            type=type,
            error=f"cannot parse output: {exc}",
            stdout=stdout or text[:4000],
            stderr=stderr,
            duration_s=duration_s,
        )
        return fail_payload(result, result.error or "parse failed")

    result = TaskResult(
        task=task,
        type=type,
        ok=True,
        outputs=values,
        stdout=stdout or text,
        stderr=stderr,
        duration_s=duration_s,
    )
    return result.to_dict()
