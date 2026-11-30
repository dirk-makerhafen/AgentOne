"""Durable subagent-delivery rail backed by ``MessageType.SUBAGENT_RESULT``.

No table is added for delivery state: the parent-side ``subagent_result``
message *is* the delivery record.  It is created hidden at spawn time and
carries ``delivery_id`` (the child's initial ``AgentTaskCall`` pk) in its part
``template_data``.

States stored in ``template_data["status"]``:

* ``pending``   — spawned, result not admitted yet
* ``delivered`` — visible result message was admitted (may have woken parent)
* ``claimed``   — an explicit ``await_subtask`` consumed the result in-turn
"""
from __future__ import annotations

from typing import Any

from django.db import transaction

from server.models.content import GenericContent
from server.models.enums.message_enums import (
    MessageContentType,
    MessagePartType,
    MessageRole,
    MessageType,
)
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
from server.models.message import Message
from server.models.sessions.session import SessionModel


PENDING = "pending"
DELIVERED = "delivered"
CLAIMED = "claimed"

WAKE_NONE = "none"
WAKE_PARKED = "parked"
WAKE_LIVE = "live"
WAKE_SCHEDULED = "scheduled"
WAKE_CLAIMED = "claimed"

COMPLETED = "completed"
PARTIAL = "partial"

_SUBAGENT_RESULT_TEMPLATE = (
    "A task was finished by subagent '{{child_agent}}' session #{{subagent_id}}\n"
    "Task: {{task_summary}}\n"
    "Result status: {{result_status}}\n"
    "Result: {{result}}"
)


def _delivery_marker_qs(session_model: SessionModel):
    """Parent messages that carry a ``delivery_id`` marker.

    The JSON substring lookup is intentionally broad: it avoids depending on
    ``json.dumps`` spacing.  Exact id matching happens in :func:`_find_marker`,
    because ``"delivery_id": 42`` is also a substring of
    ``"delivery_id": 4242``.
    """
    return Message.objects.filter(
        session_id=session_model.pk,
        message_type=MessageType.SUBAGENT_RESULT,
        parts__template_data__content__contains='"delivery_id"',
    ).distinct()


def _marker_part(message: Message):
    return message.parts.filter(type=MessagePartType.MESSAGE).order_by("pk").first()


def _marker_data(message: Message) -> dict[str, Any]:
    part = _marker_part(message)
    if part is None or part.template_data is None:
        return {}
    try:
        data = part.template_data.get()
    except Exception:  # pylint: disable=broad-exception-caught
        return {}
    return data if isinstance(data, dict) else {}


def _find_marker(session_model: SessionModel, delivery_id: int):
    """Find the marker whose stored ``delivery_id`` is exactly *delivery_id*."""
    wanted = int(delivery_id)
    for message in _delivery_marker_qs(session_model).order_by("pk"):
        data = _marker_data(message)
        try:
            marker_id = int(data.get("delivery_id"))
        except (TypeError, ValueError):
            continue
        if marker_id == wanted:
            return message, data
    return None


def get_delivery_marker(session: Any, delivery_id: int):
    """Return ``(message, data)`` for a delivery, or ``None``."""
    return _find_marker(session.model, delivery_id)


def _create_marker(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    session: Any,
    delivery_id: int,
    subagent_id: int | None,
    summary: str,
    start_turn: bool,
    child_agent_name: str = "",
    status: str = PENDING,
) -> Message:
    data = {
        "delivery_id": int(delivery_id),
        "subagent_id": subagent_id,
        "child_agent": child_agent_name,
        "task_summary": summary or "",
        "status": status,
        "start_turn": bool(start_turn),
        "result_status": "",
        "result": "",
    }
    message = session._persist_message(  # pylint: disable=protected-access
        role=MessageRole.USER,
        message_type=MessageType.SUBAGENT_RESULT,
        parts=[
            {
                "type": MessagePartType.MESSAGE,
                "content_type": MessageContentType.TEMPLATE,
                "content": _SUBAGENT_RESULT_TEMPLATE,
                "template_data": data,
            }
        ],
        hide_from_context=True,
    )
    return message


def create_marker(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    session: Any,
    delivery_id: int,
    subagent_id: int | None,
    summary: str,
    start_turn: bool = True,
    child_agent_name: str = "",
) -> Message:
    """Create the hidden pending marker at spawn time (idempotent)."""
    with transaction.atomic():
        SessionModel.objects.select_for_update().get(pk=session.model.pk)
        existing = _find_marker(session.model, delivery_id)
        if existing:
            return existing[0]
        return _create_marker(
            session,
            delivery_id,
            subagent_id,
            summary,
            start_turn,
            child_agent_name,
            status=PENDING,
        )


def _set_marker_data(message: Message, data: dict[str, Any]) -> None:
    part = _marker_part(message)
    if part is None:
        return
    part.atomic_update(template_data=GenericContent.from_data(data))


def _dispatch_wake(session: Any, message: Message) -> Any:
    """Park one ``process_turn`` for an admitted result.

    The delivery task itself is a live call in this session, so a plain
    ``add_user_message(execute_turn=True)`` would park its ingest behind the
    caller (``_has_active_call`` includes the current call).  Parking a
    ``process_turn`` here avoids that self-deadlock: the session drain releases
    it once the delivery call ends and no other work is live.
    """
    process_turn = session.get_task("process_turn")
    if process_turn is None:
        return None
    return session._park_call(  # pylint: disable=protected-access
        process_turn, {"message": message}
    )


def _wake_call_qs(session: Any, message: Message):
    """All ``process_turn`` calls whose trigger is *message*."""
    from server.models.tasks.agent_task_call import AgentTaskCall  # pylint: disable=import-outside-toplevel

    return AgentTaskCall.objects.filter(
        session_id=session.model.pk,
        task_definition__name="process_turn",
        carguments_json__contains={"message": {"_type": "Message", "pk": message.pk}},
    )


def _cancel_wake(session: Any, message: Message) -> None:
    """Cancel every non-running ``process_turn`` wake for *message*.

    ``ACTIVE_QUEUED``, ``WAITING_RETRY`` and similar states have not built the
    parent prompt yet, so they are still cancellable. Only ``ACTIVE_RUNNING``
    is the live turn: cancelling it mid-tool-call would fail the current root
    call and cascade into the claim itself.
    """
    # Imported lazily: call_scheduler imports runtime/session modules at load time.
    from runtime.tasks.call_scheduler import CallScheduler  # pylint: disable=import-outside-toplevel

    calls = (
        _wake_call_qs(session, message)
        .exclude(status=TaskCallStatus.ENDED)
        .exclude(status_detail=TaskCallStatusDetail.ACTIVE_RUNNING)
    )
    for call in calls:
        CallScheduler._cancel_safe(  # pylint: disable=protected-access
            call.pk, 0, TaskCallStatusDetail.ENDED_CANCELLED
        )


def _wake_state(session: Any, message: Message) -> str:
    """Whether *message*'s wake is absent, cancellable, or already running."""
    calls = _wake_call_qs(session, message).exclude(status=TaskCallStatus.ENDED)
    if calls.filter(status_detail=TaskCallStatusDetail.ACTIVE_RUNNING).exists():
        return WAKE_LIVE
    if calls.exists():
        return WAKE_PARKED
    return WAKE_NONE


def claim_delivery_state(session: Any, delivery_id: int) -> tuple[Message, str]:
    """Claim a delivery and report whether its result must be returned in-turn."""
    with transaction.atomic():
        SessionModel.objects.select_for_update().get(pk=session.model.pk)
        found = _find_marker(session.model, delivery_id)
        if found is None:
            message = _create_marker(
                session, delivery_id, None, "", False, status=CLAIMED
            )
            return message, WAKE_NONE

        message, data = found
        current_status = data.get("status")
        if current_status == CLAIMED:
            return message, WAKE_CLAIMED

        was_delivered = current_status == DELIVERED
        if was_delivered:
            _cancel_wake(session, message)
            wake_state = _wake_state(session, message)
            if wake_state == WAKE_PARKED:
                # A wake survived cancellation; it will admit the body later,
                # so the caller must not emit a second copy now.
                wake_state = WAKE_SCHEDULED
        else:
            wake_state = WAKE_NONE

        data.update(status=CLAIMED, result_status="", result="")
        _set_marker_data(message, data)
        message.atomic_update(hide_from_context=True)
        return message, wake_state


def claim_delivery(session: Any, delivery_id: int) -> Message:
    """Claim a delivery for the current turn: hidden marker, no future wake."""
    return claim_delivery_state(session, delivery_id)[0]


def deliver_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    session: Any,
    delivery_id: int,
    result_text: str,
    summary: str | None = None,
    start_turn: bool | None = None,
    result_status: str = COMPLETED,
) -> bool:
    """Admit a child result once, returning True only when it was newly delivered."""
    with transaction.atomic():
        SessionModel.objects.select_for_update().get(pk=session.model.pk)
        found = _find_marker(session.model, delivery_id)
        if found is None:
            message = _create_marker(
                session, delivery_id, None, summary or "", bool(start_turn)
            )
            data = _marker_data(message)
        else:
            message, data = found

        status = data.get("status")
        if status in (CLAIMED, DELIVERED):
            return False

        if start_turn is None:
            start_turn = bool(data.get("start_turn", True))
        data.update(
            status=DELIVERED,
            result_status=result_status,
            result=result_text or "",
            start_turn=bool(start_turn),
        )
        if summary:
            data["task_summary"] = summary
        _set_marker_data(message, data)
        message.atomic_update(hide_from_context=False)
        if start_turn:
            _dispatch_wake(session, message)
        return True


def schedule_subagent_delivery(
    parent: Any,
    child: Any,
    summary: str,
    taskcall: Any,
    start_turn: bool = True,
) -> int:
    """Create the marker and schedule the internal delivery task."""
    delivery_id = int(taskcall.pk)
    create_marker(
        parent,
        delivery_id,
        child.model.pk,
        summary,
        start_turn=start_turn,
        child_agent_name=child.agent.name,
    )
    parent.get_task("ingest_subagent_result").delay(
        child_session_pk=child.model.pk,
        summary=summary,
        result=taskcall,
        delivery_id=delivery_id,
        start_turn=start_turn,
    )
    return delivery_id
