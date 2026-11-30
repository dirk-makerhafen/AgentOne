
from __future__ import annotations

import secrets
import string
from datetime import datetime
from typing import Any

from runtime.session.session import Session
from runtime.subagent_delivery import schedule_subagent_delivery
from server.models.enums.session_enums import SessionType


def delegate_task(
    _session: Session,
    agentname: str | None = None,
    prompt: str = "",
    blocking: bool = True,
    start_turn: bool = True,
) -> dict[str, Any]:
    """Send a one-off task to another agent.

    Creates a fresh session for the target agent, sends *prompt* as its
    first message.  Unlike ``start_subsession``, every call creates a new
    uniquely-named session — use ``start_subsession`` if you need a named,
    reusable background session that you can message repeatedly.

    When *blocking* is ``True``: your turn pauses until the agent finishes.
    The ``result`` field will contain the agent's final reply (a message
    dict with ``content``, ``role``, etc.).

    When *blocking* is ``False``: returns a delivery handle immediately. The
    agent's reply is admitted through the durable ``subagent_result`` rail.
    ``start_turn`` controls whether that admission starts a new parent turn.

    See also: ``spawn_subtask`` (same idea but forks your current session),
    ``start_subsession`` (named persistent background sessions).

    Args:
        prompt: The task description to execute. This must be a plain-language
            task description in your own words — not a tool-call string, and
            never a final_result(...) call. The subagent will call final_result
            itself when done.
        agentname: Optional name of the agent to perform the task. Run
            ``get_available_agents`` to see valid names. Defaults to the same agent as you.
        blocking: Deprecated. ``True`` waits for the result via framework
            auto-await; ``False`` submits and delivers later. Defaults to ``True``.
        start_turn: For non-blocking delivery, whether the result starts a new
            parent turn. Defaults to ``True``.

    Returns:
        Blocking mode (blocking=True):
            ``{"result": {message dict}, "session_pk": int}``
        Non-blocking mode (blocking=False):
            ``{"result": "delegated", "subagent_id": int, "delivery_id": int}``
        On error:
            ``{"error": "Agent '<name>' not found"}``
    """

    if not prompt:
        return {"error": f"You must provide a prompt to delegate a task"}
    if not agentname:
        agentname = _session.agent.name

    # Multiple calls in one response can land in the same millisecond; the
    # random suffix keeps names unique per parent (name+parent has a DB constraint).
    rnd = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))

    name = f"p{_session.model.pk}:{agentname}:{datetime.now().strftime('%Y.%m.%d-%H:%M:%S.%f')[:-3]}-{rnd}"
    description = prompt[:100] + "..." if len(prompt) > 100 else ""

    if agentname == _session.agent.name:
        # Delegating to ourselves is a settings-only fork: inherit our session
        # config, but start a fresh message chain (no history link).
        child_session = _session.fork(
            name=name,
            description=description,
            session_type=SessionType.SUBTASK_DELEGATE,
            group_key="subagent:delegate",
        )
    else:
        child_session = _session.spawn_subagent(
            agentname,
            name=name,
            description=description,
            session_type=SessionType.SUBTASK_DELEGATE,
            group_key="subagent:delegate",
        )
        if child_session is None:
            return {"error": f"Agent '{agentname}' not found"}


    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    working_dir = child_session.workspace.path if child_session.workspace else "unknown"
    parts = [
        f"It is now {now}, your working dir is '{working_dir}'.\n",
        "You are running as a subtask for another agent. "
        "When your work is complete, finish by invoking the final_result tool directly "
        "with your result as its content argument. "
        "Do not return your result as plain text only. Your task:\n",
        prompt,
    ]
    taskcall = child_session.add_user_message(parts)

    if blocking:
        return taskcall

    delivery_id = schedule_subagent_delivery(
        _session, child_session, prompt, taskcall, start_turn=start_turn
    )
    return {
        "result": "delegated",
        "subagent_id": child_session.model.pk,
        "delivery_id": delivery_id,
    }
