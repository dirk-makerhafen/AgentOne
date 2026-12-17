"""Internal parse stage: coerce a body result into the declared outputs.

It runs after the body (prompt/agent) or as the only stage (script) and returns
a JSON-safe :class:`runtime.workflows.results.TaskResult` dict.  On an
unusable result it attaches the failure sentinel so the run ends ``FAILURE``
while keeping the full result in ``result_json``.  The one exception: an agent
result that only fails to *parse* (with ``corrections`` left) is sent back to
the same child session for a corrected reply; this stage then returns the
follow-up parse call instead, which auto-await resolves in its place.

Not LLM-callable.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows import steps as workflow_steps
from runtime.workflows.results import (
    TaskResult,
    agent_text,
    fail_payload,
    latest_session_message,
    raw_error,
    raw_text,
    session_end_reason,
)
from runtime.workflows.types import TypeMismatch, describe_declared, parse_declared


def workflow_parse(
    _session: Session,
    task: str,
    type: str,
    output: Any = None,
    outputs: dict[str, Any] | None = None,
    parser: str = "auto",
    source: Any = None,
    raw: Any = None,
    ok: bool = True,
    error: str | None = None,
    stdout: str = "",
    stderr: str = "",
    duration_s: float = 0.0,
    child_session_pk: int | None = None,
    corrections: int = 0,
    attempt: int = 0,
    min_message_pk: int | None = None,
    **reserved: Any,
) -> dict[str, Any]:
    """Coerce *source*/*raw* into the declared outputs."""
    text = raw_text(raw) if raw is not None else ""
    body_ok = bool(ok)
    body_error = error
    child_message = None

    if source is not None:
        source_error = raw_error(source)
        if source_error:
            body_ok = False
            body_error = body_error or source_error
        if child_session_pk:
            child_message = latest_session_message(int(child_session_pk))
            text = agent_text(child_message) or text or raw_text(source)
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

    if min_message_pk is not None and child_session_pk:
        # A correction attempt must yield a *new* assistant message in the
        # child session; otherwise latest_session_message would hand back
        # the very answer already rejected and we'd loop on it.
        current_pk = child_message.pk if child_message is not None else None
        if current_pk is None or current_pk <= min_message_pk:
            error = (
                f"correction attempt {attempt} produced no new answer "
                f"(child session {child_session_pk} has no message after #{min_message_pk})"
            )
            result = TaskResult.failed(
                task=task,
                type=type,
                error=error,
                stdout=stdout or text,
                stderr=stderr,
                duration_s=duration_s,
            )
            return fail_payload(result, result.error or "correction produced no answer")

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

    try:
        values = parse_declared(
            text, parser=parser, output=output, outputs=dict(outputs or {})
        )
    except (TypeMismatch, ValueError) as exc:
        if child_session_pk and corrections > 0:
            followup = _dispatch_agent_correction(
                session=_session,
                task=task,
                type=type,
                output=output,
                outputs=dict(outputs or {}),
                parser=parser,
                error=str(exc),
                bad_text=text,
                child_session_pk=int(child_session_pk),
                corrections_left=int(corrections),
                attempt=int(attempt),
                stdout=stdout,
                stderr=stderr,
                duration_s=duration_s,
                reserved=reserved,
            )
            if followup is not None:
                return followup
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


def _correction_text(error: str, bad_text: str, description: str) -> str:
    """Message asking the same agent for a parsable re-answer."""
    return (
        "Your final_result was rejected by the workflow result parser "
        f"and cannot be used:\n{error}\n\n"
        f"Your previous answer:\n{bad_text.strip()[:4000]}\n\n"
        f"Expected format:\n{description}\n\n"
        "Reply again by calling final_result with exactly this format. "
        "Do not repeat file writes or other changes you already made; "
        "only correct the reply text unless a correction genuinely "
        "requires a change."
    )


def _dispatch_agent_correction(
    *,
    session: Any,
    task: str,
    type: str,
    output: Any,
    outputs: dict[str, Any],
    parser: str,
    error: str,
    bad_text: str,
    child_session_pk: int,
    corrections_left: int,
    attempt: int,
    stdout: str,
    stderr: str,
    duration_s: float,
    reserved: dict[str, Any],
) -> Any:
    """Send the correction to the agent's own session and dispatch the
    follow-up parse; return that parse call, or ``None`` when no
    correction could be dispatched (the caller then fails as before)."""
    try:
        from server.models.sessions.session import SessionModel

        model = SessionModel.objects.filter(pk=child_session_pk).first()
        if model is None:
            return None
        before = latest_session_message(child_session_pk)
        before_pk = before.pk if before is not None else 0
        description = describe_declared(parser, output=output, outputs=outputs)
        call = model.get_runtime().add_user_message(
            _correction_text(error, bad_text, description)
        )
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    inputs = {
        **reserved,
        "task": task,
        "type": type,
        "output": output,
        "outputs": outputs,
        "parser": parser,
        "source": call,
        "ok": True,
        "error": None,
        "stdout": stdout,
        "stderr": stderr,
        "duration_s": duration_s,
        "child_session_pk": child_session_pk,
        "corrections": corrections_left - 1,
        "attempt": attempt + 1,
        "min_message_pk": before_pk,
    }
    return workflow_steps.dispatch_helper(
        workflow_steps.PARSE_TASK,
        session=session,
        task_id=f"{workflow_steps.PARSE_TASK}:{task}",
        inputs=inputs,
    )
