from __future__ import annotations

from typing import Any

from django.utils import timezone

from runtime.session.session import Session
from runtime.subagent_delivery import claim_delivery, get_delivery_marker
from server.models.sessions.session import SessionModel
from server.models.tasks.agent_task_call import AgentTaskCall


def _latest_delivery_call(child: SessionModel) -> AgentTaskCall | None:
    return (
        AgentTaskCall.objects.filter(
            session=child,
            task_definition__name="ingest_user_message",
        )
        .order_by("-created_at")
        .first()
    )


def _resolve_child(
    _session: Session,
    subagent_id: int | None,
    delivery_id: int | None,
    sessionname: str | None,
) -> tuple[SessionModel | None, dict[str, Any] | None]:
    """Resolve a child by id, delivery handle, or name."""
    if delivery_id is not None:
        call = AgentTaskCall.objects.filter(pk=delivery_id).first()
        if call is None:
            return None, {"error": f"Delivery '{delivery_id}' not found"}
        subagent_id = call.session_id

    children = SessionModel.objects.filter(parent_session=_session.model)
    if subagent_id is not None:
        child = children.filter(pk=subagent_id).first()
    elif sessionname is not None:
        child = children.filter(name=sessionname).first()
    else:
        return None, {
            "error": "Provide subagent_id, delivery_id, or sessionname"
        }

    if child is None:
        return None, {"error": "Subagent not found"}
    return child, None


def _describe_delivery(
    _session: Session,
    child: SessionModel,
    delivery_id: int | None = None,
) -> dict[str, Any]:
    """Describe *delivery_id* (or the child's newest delivery when omitted)."""
    if delivery_id is None:
        call = _latest_delivery_call(child)
        delivery_id = call.pk if call else None
    info: dict[str, Any] = {
        "delivery_id": delivery_id,
        "delivery_status": None,
        "result_status": None,
    }
    if delivery_id is not None:
        marker = get_delivery_marker(_session, delivery_id)
        if marker is not None:
            _, data = marker
            info["delivery_status"] = data.get("status")
            info["result_status"] = data.get("result_status") or None
    return info


def _describe_child(
    _session: Session,
    child: SessionModel,
    delivery_id: int | None = None,
) -> dict[str, Any]:
    lsv = child.latest_session_version
    agent = lsv.agent if lsv else None
    return {
        "subagent_id": child.pk,
        "session_name": child.name,
        "agent": agent.name if agent else "?",
        "status": "active" if child.is_active else "idle",
        "description": (lsv.description if lsv else "") or "",
        "turn_count": child.turn_count,
        "last_active_at": child.last_active_at.isoformat() if child.last_active_at else "",
        **_describe_delivery(_session, child, delivery_id),
    }


def subagents(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements
    _session: Session,
    action: str = "list",
    subagent_id: int | None = None,
    delivery_id: int | None = None,
    sessionname: str | None = None,
    prompt: str = "",
    start_turn: bool = True,
) -> dict[str, Any]:
    """Inspect and control subagents you created.

    Args:
        action: ``list``, ``get``, ``send``, or ``stop``.
        subagent_id: Child session id (from ``spawn_subtask``).
        delivery_id: Delivery handle (from ``spawn_subtask``).
        sessionname: Child session name (for named subsessions).
        prompt: Required for ``send``; the follow-up task text.
        start_turn: For ``send``, whether the follow-up result starts a new
            parent turn when delivered asynchronously.

    Returns:
        A JSON-safe dict. ``list`` returns ``{"subagents": [...]}``; ``get``
        returns one description; ``send`` returns a delivery handle; ``stop``
        confirms the child was ended. Errors return ``{"error": str}``.
    """
    action = (action or "list").lower()

    if action == "list":
        children = SessionModel.objects.filter(
            parent_session=_session.model,
        ).order_by("-created_at")
        return {"subagents": [_describe_child(_session, child) for child in children]}

    if action not in {"get", "send", "stop"}:
        return {"error": f"Unknown subagents action '{action}'"}

    child, error = _resolve_child(
        _session, subagent_id, delivery_id, sessionname
    )
    if error is not None:
        return error
    assert child is not None

    if action == "get":
        return _describe_child(_session, child, delivery_id)

    if action == "send":
        if not (prompt or "").strip():
            return {"error": "A prompt is required for action='send'"}
        # Sibling script: the loader puts this directory on sys.path.
        from message_subsession import message_subsession  # pylint: disable=import-outside-toplevel

        return message_subsession(
            _session,
            sessionname=child.name,
            prompt=prompt,
            blocking=False,
            start_turn=start_turn,
        )

    # stop: suppress the requested (or newest) delivery, then end the child.
    target_delivery_id = delivery_id
    if target_delivery_id is None:
        call = _latest_delivery_call(child)
        target_delivery_id = call.pk if call else None
    if target_delivery_id is not None:
        claim_delivery(_session, target_delivery_id)
    updated = SessionModel.objects.filter(pk=child.pk, is_active=True).update(
        is_active=False, last_active_at=timezone.now()
    )
    if updated:
        child.publish("update")
        return {"result": f"Subagent '{child.name}' ended"}
    return {"result": f"Subagent '{child.name}' was already inactive"}
