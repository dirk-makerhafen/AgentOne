"""
Saves the assistant's response message, links tool calls, and decides
whether to continue the agent loop or end the turn.

Decision logic:
  - final_result called? -> stop (return message)
  - Max turns reached? -> stop (return message)
  - Max unattended turns reached? -> stop (return message)
  - Root task has cross-session parent still waiting? -> requires final_result
    (text-only without final_result continues loop)
  - Otherwise (no tool calls, text only) -> stop (return message)
"""

from __future__ import annotations

import re
from typing import Any
import json
from runtime.session.session import Session
from server.models.content import GenericContent
from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole, MessageType
from server.models.enums.session_enums import SessionType
from server.models.message import Message, MessagePart
from server.models.queries.response import Response
from server.models.enums.task_enums import TaskRunStatus



def _looks_like_markdown(content: str) -> bool:
    """Heuristic: does the assistant text look like a formatted markdown answer?

    Counts structural markdown markers (headings, list items, code fences,
    tables, blockquotes, bold, horizontal rules). A formatted final answer
    usually carries several of these; a plain sentence mid-task carries none.
    """
    if not content or not content.strip():
        return False
    markers = 0
    has_heading = False
    has_code_fence = False
    for line in content.strip().splitlines():
        s = line.strip()
        if re.match(r"^#{1,6}\s", s):
            has_heading = True
            markers += 1
        elif re.match(r"^```", s):
            has_code_fence = True
            markers += 1
        elif re.match(r"^([-*+])\s", s) or re.match(r"^\d{1,3}[.)]\s", s):
            markers += 1
        elif re.match(r"^\|.*\|$", s):
            markers += 1
        elif s.startswith("> ") or s == "---":
            markers += 1
        elif re.search(r"\*\*[^*]+\*\*", s):
            markers += 1
    if has_heading or has_code_fence:
        return True
    return markers >= 2


def _load_todolist_items(_session: Session) -> list[dict[str, Any]]:
    """Return the current todo items from the latest stored call payload.

    Reads the most recent successful ``todolist_action`` call and returns
    its ``"items"`` list. Returns an empty list when no call was recorded
    yet or the payload carries no items. Never raises: unusable payloads
    (missing anchor, malformed envelope) read as an empty list.
    """
    action_task = _session.get_task("todolist_action")
    if not action_task:
        return []
    raw = action_task.lastest_result()
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and isinstance(raw[1], dict):
        payload = raw[1]
    elif isinstance(raw, dict):
        payload= raw
    else:
        payload = {}
    items = payload.get("items", [])
    return [it for it in items if isinstance(it, dict)]


def _pop_next_todo_message(_session: Session, message: Message) -> tuple[Message | None , Any]:
    """If todo auto-processing is on and items remain, inject the next one.

    Called when the current task just finished (``final_result`` was seen).
    The list is event-sourced from the ``todolist_action`` anchor history;
    the pop is recorded via an async dispatch and the oldest pending item
    read just before is wrapped as a USER message, so the loop continues
    with the next item instead of returning to the user.  The auto flag is
    user-controlled (session settings) and never settable by the agent.

    Returns the new message, or *None* when there is nothing to do (auto
    off, list empty, subtask session, anchor unavailable).  Kept
    dependency-free on purpose: scripts run from isolated runtime folders,
    so the state is (re-)read inline instead of importing the todo group.
    """



    if not _session._get_session_setting("todo_auto_process"):
        return None
     
    items = _load_todolist_items(_session)
    pending = [it for it in items if it.get("status") == "pending"]
    if not pending:
        return None
    first = pending[0]
    remaining = len(pending) - 1


    action_task = _session.get_task("todolist_action")
    store_function_response = action_task.delay(
        action="update",
        task_id=first.get("task_id"),
        text=first.get("text"),
        status="in_progress",
        **(dict(depends_on=first.get("depends_on")) if first.get("depends_on") else {}),
    )
    todolist_task_result = _session.get_task("todolist_action_response").delay(store_function_response=store_function_response)

    sv = _session.get_version_model()
    next_message = Message.objects.create(
        role=MessageRole.USER,
        message_type=MessageType.SYSTEM_NOTICE,
        session=sv.session,
        session_version=sv,
        # Chain after the current tail, not the just-finished message: an
        # async side effect (e.g. a compaction INFO notice) may have
        # extended the chain in between — reusing `message` would fork it.
        prev_message=_session.get_last_message() or message,
    )
    next_message.add_part(
        type=MessagePartType.MESSAGE,
        content_type=MessageContentType.TEXT,
        content=(
            f"<SYSTEM NOTICE>Todo list auto-processing is enabled."
            f"Next item: {json.dumps(first)}\n"
            f"({remaining} remaining after this one)\n"
            f"Work on this now. When done with this task, call final_result(content='...') "
            f"and the next task will be fed automatically from the todo list</SYSTEM NOTICE>"
        ),
    )
    # Two-phase write (see Message.save): publish only now parts exist.
    next_message.publish("create")
    return next_message, todolist_task_result


def _persisted_parts_dicts(message: Message) -> list[dict[str, Any]]:
    """Rebuild decide-readable part dicts from persisted ``MessagePart`` rows.

    Same shape as the live ``parts`` list (``type``/``content`` keys plus a
    ``tool_call`` key exactly when a call is attached), in insertion order.
    Pure read — used when the live list did not survive the chain (see the
    ``parent_message`` fallback in ``decide_next_step``).  Never raises.
    """
    try:
        rows = message.parts.order_by("pk")
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for part in rows:
        try:
            content = part.content.get() if part.content else ""
        except Exception:
            content = ""
        entry: dict[str, Any] = {"type": part.type, "content": content}
        try:
            tool_call = part.tool_call
        except Exception:
            tool_call = None
        if tool_call is not None:
            entry["tool_call"] = tool_call
        out.append(entry)
    return out


#: Session types that are single-use workers for a parent (workflow steps,
#: forks): they get the max-turns grace below.  Interactive sessions do not.
_SUBTASK_TYPES = (
    SessionType.SUBTASK_FORK,
    SessionType.SUBTASK_DELEGATE,
    SessionType.SUBTASK_COMPACT,
    SessionType.SUBTASK_HOOK,
)

#: Extra responses a subtask session may still make after hitting
#: ``max_turns`` — exclusively to call ``final_result`` with the result of
#: the work already done (enforced by the notice text, not by tool
#: filtering: a grace turn that calls another tool simply burns grace).
_MAX_TURNS_GRACE = 2


def _max_turns_grace_notice(_session: Session, message: Message) -> Message | None:
    """User SYSTEM_NOTICE chained after the tail, ordering final_result now.

    Returns ``None`` when the session version cannot be resolved (stub
    sessions in tests), in which case the caller ends the session as
    before.  Never raises.
    """
    try:
        sv = _session.get_version_model()
        get_last = getattr(_session, "get_last_message", None)
        prev_message = (get_last() if get_last else None) or message
        grace_used = _session.current_turn_count - _session.max_turns
        remaining = _MAX_TURNS_GRACE - grace_used
        turns_word = "turn" if remaining == 1 else "turns"
        notice = Message.objects.create(
            role=MessageRole.USER,
            message_type=MessageType.SYSTEM_NOTICE,
            session=sv.session,
            session_version=sv,
            prev_message=prev_message,
        )
        notice.add_part(
            type=MessagePartType.MESSAGE,
            content_type=MessageContentType.TEXT,
            content=(
                "<SYSTEM NOTICE>You have reached the maximum number of turns "
                f"for this session. Do not call any more tools. Call "
                f"final_result(content='your answer') now, based on the work "
                f"you have already done — you have {remaining} {turns_word} "
                "left to finish, then this session ends without a result."
                "</SYSTEM NOTICE>"
            ),
        )
        notice.publish("create")
        return notice
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def decide_next_step(_session: Session, response: Response, parts: list[dict[str, Any]], message: Message, **kwargs: Any) -> Message:
    violated = kwargs.get("tool_allowlist_violated")
    if violated:
        # Strict allowlist breach (see SettingsModel.tool_call_allowlist):
        # the off-task session (e.g. a compaction fork that kept working
        # instead of summarizing) ends here — no turn counted, no
        # process_turn dispatched.  The parent sees no usable result and
        # reforks cache-hot.  This deliberately wins over a co-emitted
        # final_result: a mixed response proves the fork is off-task, and a
        # fresh cache-hot fork is cheaper than trusting it.
        _session.request_end(reason="allowlist_violation")
        return message

    _session.count_turn()
    _session.count_unattended_turn()
    is_final_result = False

    # Final-result detection runs BEFORE the max-turns check below: an
    # agent that spends its last allowed turn calling final_result has
    # finished properly and must not be ended as ``max_turns_reached``
    # (which downstream workflow parsing reads as "returned nothing").
    parent_message = kwargs.get("parent_message")
    walk_message = message
    if not parts and parent_message is not None:
        # Compaction-retry flattening (see parts_vs_message.md §8): the
        # continuation repoint replaced this step's result with the
        # wrapper's dict, whose response/parts are the compact chain's
        # (empty) — so read this turn back off the parent assistant
        # message's persisted parts instead.  Without this, every
        # retried-compaction turn looks like "no tool calls, no message".
        parts = _persisted_parts_dicts(parent_message)
        walk_message = parent_message

    has_tool_calls = kwargs.get("has_tool_calls")

    if has_tool_calls is None:
        # Direct/test invocation without the ingest flags: derive locally.
        has_tool_calls = any(True for part in parts if "tool_call" in part) if parts else False
    has_message = kwargs.get("has_message")
    if has_message is None:
        has_message = any(True for part in parts if part["type"] == MessagePartType.MESSAGE) if parts else False

    if kwargs.get("has_final_result"):  # agent did call final_result tool
        is_final_result = True

    elif has_message and not has_tool_calls:  
        # Heuristic guestimation if session is over
        message_parts = [ part for part in parts if part["type"] == MessagePartType.MESSAGE]
        last_content = str(message_parts[-1].get("content", "")).strip()
        if last_content.endswith("?"): # the agent ended with a question, return to user
            is_final_result = True
        else:
            all_content = "\n".join(str(part.get("content", "")) for part in message_parts).strip()
            if _looks_like_markdown(all_content): # the result is markdown formatted, return to user
                is_final_result = True
 
    if is_final_result:
        # return final result, add new task from todo list of needed/possible
        next_todo = _pop_next_todo_message(_session, message)
        if next_todo is not None:
            next_message, todolist_task_result = next_todo
            _session.get_task("process_turn").delay(message=next_message, todolist_task_result_to_ignore=todolist_task_result) # chain these, process_turn ignores kwargs anyway
        # Single-use subtask sessions end with their final result (they are
        # never returned to). Persistent SESSION/SUBSESSION stay active.
        # ``request_end`` dispatches the ``session_end`` task, which is the
        # anchor for ``session_end`` intercept hooks.
        if _session.session_type in (
            SessionType.SUBTASK_FORK,
            SessionType.SUBTASK_DELEGATE,
            SessionType.SUBTASK_COMPACT,
            SessionType.SUBTASK_HOOK,
        ):
            _session.request_end(reason="final_result")
        return message

    # Max turns reached without a final_result.  Subtask sessions (the
    # workflow-step agents) get a short grace of extra turns whose only
    # job is to emit that final_result: the notice forbids further tool
    # work, so the agent summarises what it already did instead of the
    # session dying mid-work with no usable result.  The turn counter
    # itself bounds the grace — each grace response increments it, so
    # after ``_MAX_TURNS_GRACE`` extra responses the session ends for
    # real.  Interactive sessions keep the immediate end.
    if _session.max_turns and _session.current_turn_count >= _session.max_turns:
        grace_used = _session.current_turn_count - _session.max_turns
        if _session.session_type in _SUBTASK_TYPES and grace_used < _MAX_TURNS_GRACE:
            notice = _max_turns_grace_notice(_session, message)
            if notice is not None:
                return _session.get_task("process_turn").delay(message=notice)
        _session.request_end(reason="max_turns_reached")
        return message

    if _session.max_unattended_turns and _session.current_unattended_turn_count >= _session.max_unattended_turns:
        return message

    # Check empty/dumm assistant responses, insert hint if needed
    MAX_NO_TOOL_ASSISTANT_TURNS = 3
    warn_no_toolcall_loop = True
    no_tool_turn_count = 0
    pmessage = walk_message
    for _ in range(MAX_NO_TOOL_ASSISTANT_TURNS):
        if not pmessage or (pmessage.role != MessageRole.ASSISTANT and pmessage.role != MessageRole.TOOL ) or (pmessage.response and pmessage.response.tool_calls):
            warn_no_toolcall_loop = False
            break
        no_tool_turn_count += 1
        pmessage = pmessage.prev_message

    if warn_no_toolcall_loop:
        prev_message = _session.get_last_message() or message
        sv = _session.get_version_model()
        message = Message.objects.create(role=MessageRole.USER, message_type=MessageType.SYSTEM_NOTICE, session=sv.session, session_version=sv, prev_message=prev_message)
        hint_prompt = (
            f"<SYSTEM NOTICE>You have responded {no_tool_turn_count} times in a row without using any tools. "
            "If your task is complete, call final_result(content='your answer') to finish. "
            "If you need to continue working, use a tool in your next response.</SYSTEM NOTICE>"
        )
        message.add_part(type=MessagePartType.MESSAGE, content_type=MessageContentType.TEXT, content=hint_prompt)


    # add turn ending warning to sub agents to they know to wrap it up and return to the parent agent
    if _session.max_turns and _session.session_type in (SessionType.SUBTASK_FORK, SessionType.SUBTASK_DELEGATE, SessionType.SUBTASK_COMPACT, SessionType.SUBTASK_COMPACT):
        TURN_WARNING = None
        if _session.current_turn_count >= _session.max_turns-1:
            TURN_WARNING = ["<SYSTEM NOTICE>You have reached the maximum number of turns for this session.\n" \
                "Please call final_result(content='your answer') to finish.\n" \
                "This session will end automatically if you continue to respond without calling final_result.</SYSTEM NOTICE>"]
        elif  _session.current_turn_count >= _session.max_turns*0.80:
            TURN_WARNING =["<SYSTEM NOTICE>You are approaching the maximum number of turns for this session.\n" \
                "Please try to finish your work in the remaining turns and call final_result(content='your answer') to finish.\n",
                f"Turn {_session.current_turn_count} of { _session.max_turns} ({_session.current_turn_count/_session.max_turns*100:.1f}%) reached.</SYSTEM NOTICE>"]

        if TURN_WARNING:
            if not MessagePart.objects.filter(message__session_version__session=_session.get_version_model().session, 
                message__message_type=MessageType.SYSTEM_NOTICE, 
                message__role=MessageRole.USER, 
                content=GenericContent.from_text(TURN_WARNING[0])
            ).exists():
                sv = _session.get_version_model()
                prev_message = _session.get_last_message() or message
                message = Message.objects.create(role=MessageRole.USER, message_type=MessageType.SYSTEM_NOTICE, session=sv.session, session_version=sv, prev_message=prev_message)
                for warning in TURN_WARNING:
                    message.add_part(type=MessagePartType.MESSAGE, content_type=MessageContentType.TEXT, content=warning)   

    return _session.get_task("process_turn").delay(message=message)
