"""Internal: deliver a finished background workflow's outcome to its caller.

Created by the unified ``workflow`` tool's ``start`` action.  The call depends
on the workflow's root call (``result``), so the scheduler runs it only once the
run has ended.  It posts one ``SYSTEM_NOTICE`` into the calling session.

Delivery is *steer by default*: when the caller already has a live turn, the
notice is only written to history and that turn picks it up on its next LLM
request.  When the session is idle, a ``process_turn`` is parked so the notice
starts one.  Steering is best-effort by nature; the notice is never lost, but
an already-built query cannot see it.

Not LLM-callable.
"""

from __future__ import annotations

import json
from typing import Any

from runtime.session.session import Session

MAX_RESULT_CHARS = 4000


def workflow_notify(
    _session: Session,
    workflow: str,
    run_id: int,
    result: Any = None,
    start_turn: bool = True,
    **reserved: Any,
) -> dict[str, Any]:
    """Post a completion notice for workflow *run_id* into this session."""
    from server.models.enums.message_enums import (
        MessageContentType,
        MessagePartType,
        MessageRole,
        MessageType,
    )
    from server.models.tasks.agent_task_call import AgentTaskCall
    from runtime.workflows.inspect import detail_status

    root = AgentTaskCall.objects.filter(pk=int(run_id)).first()
    status = detail_status(root.status_detail) if root is not None else "gone"
    text = _notice_text(workflow, run_id, status, result)

    message = _session._persist_message(  # pylint: disable=protected-access
        role=MessageRole.USER,
        message_type=MessageType.SYSTEM_NOTICE,
        parts=[
            {
                "type": MessagePartType.MESSAGE,
                "content_type": MessageContentType.TEXT,
                "content": text,
            }
        ],
    )
    steering = _live_turn_exists(_session)
    wake = None
    if start_turn and not steering:
        wake = _park_turn(_session, message)
    return {
        "delivered": True,
        "workflow": workflow,
        "run_id": int(run_id),
        "status": status,
        "delivery": "steer" if steering else "turn",
        "message_id": message.pk,
        "wake_call_id": getattr(wake, "pk", None),
    }


def _live_turn_exists(session: Session) -> bool:
    """Whether the session already has a running turn to steer into."""
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.tasks.agent_task_call import AgentTaskCall

    return (
        AgentTaskCall.objects.filter(
            session_id=session.model.pk,
            task_definition__name="process_turn",
        )
        .exclude(status=TaskCallStatus.ENDED)
        .exclude(status_detail=TaskCallStatusDetail.WAITING_QUEUE)
        .exists()
    )


def _park_turn(session: Session, message: Any):
    """Park one ``process_turn`` for the notice; the session drain releases it.

    Used only when no live turn exists.  Calling ``add_user_message`` here
    would queue an ingest behind this very call, so the turn is parked
    explicitly and starts once this call ends.
    """
    process_turn = session.get_task("process_turn")
    if process_turn is None:
        return None
    return session._park_call(  # pylint: disable=protected-access
        process_turn, {"message": message}
    )


def _notice_text(workflow: str, run_id: int, status: str, result: Any) -> str:
    lines = [
        f"Background workflow '{workflow}' run_id {run_id} has finished.",
        f"Status: {status}",
    ]
    if isinstance(result, dict):
        ok = result.get("ok")
        if ok is not None:
            lines.append(f"Result: {'ok' if ok else 'failed'}")
        if result.get("error"):
            lines.append(f"Error: {result['error']}")
        outputs = result.get("outputs")
        if outputs:
            lines.append(f"Outputs: {_short(outputs)}")
        failed = result.get("failed_steps") or []
        if failed:
            lines.append(f"Failed steps: {', '.join(map(str, failed))}")
    elif result is not None:
        lines.append(f"Result: {_short(result)}")
    return "\n".join(lines)


def _short(value: Any) -> str:
    try:
        text = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + "… (truncated)"
    return text
