from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.subagent_delivery import (
    WAKE_CLAIMED,
    WAKE_LIVE,
    WAKE_SCHEDULED,
    claim_delivery_state,
)
from server.models.sessions.session import SessionModel
from server.models.tasks.agent_task_call import AgentTaskCall


def _latest_delivery_call(child_model: SessionModel) -> AgentTaskCall | None:
    return (
        AgentTaskCall.objects.filter(
            session=child_model,
            task_definition__name="ingest_user_message",
        )
        .order_by("-created_at")
        .first()
    )


def await_subtask(  # pylint: disable=too-many-return-statements
    _session: Session,
    subagent_id: int | None = None,
    delivery_id: int | None = None,
    sessionname: str | None = None,
) -> dict[str, Any] | AgentTaskCall:
    """Wait for a subagent delivery and claim it once.

    Pass ``delivery_id`` from ``spawn_subtask``, or ``subagent_id`` /
    ``sessionname`` to use the child's latest ``ingest_user_message`` call.

    The claim is recorded synchronously in the hidden ``subagent_result``
    marker, so a scheduled delivery cannot also wake the parent later.  The
    returned call is framework-awaited; its resolved value (the child's final
    result) becomes this tool's output in the current turn.
    """
    if delivery_id is None:
        if subagent_id is not None:
            child_model = SessionModel.objects.filter(
                pk=subagent_id, parent_session=_session.model
            ).first()
        elif sessionname is not None:
            child_model = SessionModel.objects.filter(
                parent_session=_session.model, name=sessionname
            ).first()
        else:
            return {"error": "Provide delivery_id, subagent_id, or sessionname"}

        if child_model is None:
            return {"error": "Subsession not found"}

        taskcall = _latest_delivery_call(child_model)
        if taskcall is None:
            return {"error": "No pending work", "subagent_id": child_model.pk}
        delivery_id = taskcall.pk
    else:
        taskcall = AgentTaskCall.objects.filter(
            pk=delivery_id, session__parent_session=_session.model
        ).first()
        if taskcall is None:
            return {"error": f"Delivery '{delivery_id}' not found"}
        child_model = taskcall.session

    _, wake_state = claim_delivery_state(_session, int(delivery_id))
    if wake_state == WAKE_CLAIMED:
        return {
            "subagent_id": taskcall.session_id,
            "delivery_id": int(delivery_id),
            "result": "already claimed",
        }
    if wake_state in (WAKE_LIVE, WAKE_SCHEDULED):
        # A running wake already put the body in this turn's context; a wake
        # that survived cancellation will put it in a later turn. Either way,
        # re-returning it here would duplicate the result.
        result_text = (
            "already delivered in the current turn"
            if wake_state == WAKE_LIVE
            else "result delivery already scheduled"
        )
        return {
            "subagent_id": taskcall.session_id,
            "delivery_id": int(delivery_id),
            "result": result_text,
        }

    lsv = child_model.latest_session_version if child_model else None
    summary = (lsv.description if lsv else "") or ""

    ingest_call = _session.get_task("ingest_subagent_result").delay(
        child_session_pk=taskcall.session_id,
        summary=summary,
        result=taskcall,
        delivery_id=int(delivery_id),
        start_turn=False,
        claim_only=True,
    )
    return {
        "subagent_id": taskcall.session_id,
        "delivery_id": int(delivery_id),
        "result": ingest_call,
    }
