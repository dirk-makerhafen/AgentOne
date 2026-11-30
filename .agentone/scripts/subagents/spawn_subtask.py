from __future__ import annotations

from datetime import datetime
import secrets
import string
from typing import Any

from runtime.session.session import Session
from runtime.subagent_delivery import schedule_subagent_delivery
from server.models.enums.session_enums import SessionType


def spawn_subtask(
    _session: Session,
    prompt: str,
    start_turn: bool = True,
) -> dict[str, Any]:
    """Fork yourself for a one-off task and return a delivery handle.

    The child inherits the full chat history up to the fork.  The tool result
    contains only the handle — ``subagent_id`` (child session pk) and
    ``delivery_id`` (the child's initial ``AgentTaskCall`` pk).  It never
    contains the child's answer.

    ``start_turn=True`` (default) admits the finished result as a
    ``subagent_result`` message and parks one parent ``process_turn`` for it.
    ``start_turn=False`` admits the same message without starting a turn; the
    parent sees it on its next turn.  Either way, an explicit
    ``await_subtask`` claims the delivery in the current turn and suppresses
    the later wake, so the result is never delivered twice.

    Args:
        prompt: Plain-language task description.  Never a tool-call string and
            never a ``final_result(...)`` call — the child calls that itself.
        start_turn: Whether a finished result should start a new parent turn.

    Returns:
        ``{"subagent_id": int, "delivery_id": int, "status": "running"}``
        or ``{"error": str}``.
    """
    if not _session.agent.get_version_model():
        return {"error": "Current agent version not found"}

    rnd = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))
    session_name = f"p{_session.model.pk}:task:{datetime.now().strftime('%Y.%m.%d-%H:%M:%S.%f')[:-3]}-{rnd}"
    child_session = _session.fork(
        name=session_name,
        description=prompt,
        session_type=SessionType.SUBTASK_FORK,
        group_key="subagent:subtask",
        preserve_history=True,
    )

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    working_dir = _session.workspace.path if _session.workspace else "unknown"
    parts = [
        f"It is now {now}, your working dir is '{working_dir}'.\n",
        "You are running as a subtask for another agent. "
        "When your work is complete, finish by invoking the final_result tool directly "
        "with your result as its content argument. "
        "Do not return your result as plain text only. Your task:\n",
        prompt,
    ]
    taskcall = child_session.add_user_message(parts)
    delivery_id = schedule_subagent_delivery(
        _session, child_session, prompt, taskcall, start_turn=start_turn
    )

    return {
        "subagent_id": child_session.model.pk,
        "delivery_id": delivery_id,
        "status": "running",
    }
