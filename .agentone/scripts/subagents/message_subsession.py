from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.subagent_delivery import (
    claim_delivery,
    create_marker,
    schedule_subagent_delivery,
)
from server.models.sessions.session import SessionModel


def message_subsession(
    _session: Session,
    sessionname: str,
    prompt: str,
    blocking: bool = False,
    start_turn: bool = True,
) -> dict[str, Any] | Any:
    """Send a follow-up message to an existing subsession.

    ``blocking=True`` returns the child's initial call for framework auto-await;
    the result is claimed in-turn and cannot be delivered again later.
    ``blocking=False`` returns a handle and the result is admitted through the
    durable ``subagent_result`` rail.  ``start_turn`` controls only whether an
    asynchronously admitted result starts a new parent turn.

    Deprecated: prefer ``await_subtask`` for waiting.
    """
    child_model = SessionModel.objects.filter(
        parent_session=_session.model, name=sessionname
    ).first()
    if child_model is None:
        return {"error": f"Subsession '{sessionname}' not found"}

    child_session = Session(session_model=child_model)
    taskcall = child_session.add_user_message([prompt])
    delivery_id = int(taskcall.pk)

    if blocking:
        create_marker(
            _session,
            delivery_id,
            child_model.pk,
            prompt,
            start_turn=False,
            child_agent_name=child_session.agent.name,
        )
        claim_delivery(_session, delivery_id)
        return taskcall

    schedule_subagent_delivery(
        _session, child_session, prompt, taskcall, start_turn=start_turn
    )
    return {
        "result": "sent",
        "subagent_id": child_model.pk,
        "delivery_id": delivery_id,
        "session_name": sessionname,
    }
