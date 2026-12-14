"""
Assembles the LLM context — system prompt, tool definitions, conversation history.
Creates a Query model that holds the full request to be sent to the API.
"""

from __future__ import annotations

import json
import traceback
from typing import Any
import datetime
from runtime.session.session import Session
from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole, MessageType
from server.models.settings import AgentToolCallSyntax
from server.models.message import Message, MessagePart
from server.models.queries.query import Query, QueryStatus
from server.models.queries.query_message import QueryMessage
from server.models.queries.query_message_part import QueryMessagePart
from runtime.reasoning_replay import reasoning_replay


def build_llm_context(_session: Session, message: Message, **kwargs: Any) -> Query:
    """
    Build a Query with system prompt, tool schemas, and conversation history.

    Steps:
    1. Create a Query record linked to the triggering message.
    2. Inject the system prompt (if set).
    3. For CUSTOM tool syntax, inject tool definitions as a system message.
    4. Load conversation history up to and including the trigger message, and repack as QueryMessages with correct roles.

    Args:
        _session: The active agent session.
        message: The message that triggered this turn (used as upper bound
                 for history loading).

    Returns:
        A Query model instance, ready for call_llm to_openai_message and send.
    """

    try:
        sv = _session.get_version_model()
        existing = Query.objects.filter(
            session_version=sv,
            status__in=[QueryStatus.WAITING, QueryStatus.ACTIVE],
        ).exists()
        if existing:
            raise RuntimeError(f"Session {sv.pk} already has a WAITING or ACTIVE query - refusing to create a duplicate")
        query = Query.objects.create(
            session=sv.session,
            session_version=sv,
            trigger_message=message,
        )

        # SYSTEM PROMPT
        if _session.system_prompt_chain:
            if _session.inherit_system_prompt and len(_session.system_prompt_chain) > 1:
                # Add each parent prompt as a separate system message (parent first)
                for prompt in _session.system_prompt_chain:
                    query.add_message(
                        role=MessageRole.SYSTEM,
                        content_type=MessageContentType.TEMPLATE,
                        content=prompt,
                        template_data={},
                    )
            else:
                # Single system prompt (default behavior)
                query.add_message(
                    role=MessageRole.SYSTEM,
                    content_type=MessageContentType.TEMPLATE,
                    content=_session.system_prompt,
                    template_data={},
                )

        # ONE-TIME SESSION BOOTSTRAP (replaces per-turn prefix injection).
        # Guidance-file autoload + index, start time, workspace path and the
        # private-folder announcement used to be re-injected here as fresh
        # QueryMessages on every turn, ahead of history — any byte change
        # invalidated the whole prompt-cache (KV-cache) prefix.  They are now
        # persisted once as normal history Messages at the start of the
        # current compaction segment (runtime/session_bootstrap.py), so later
        # turns load frozen bytes via the history walk below and the prefix
        # stays cache-hot.  After a compaction the repinned messages are
        # spliced directly behind the new marker, so this is a no-op there.
        try:
            from runtime.session_bootstrap import ensure_session_bootstrap
            ensure_session_bootstrap(_session, message)
        except Exception:
            from server.models.debug_log_entry import DebugLogEntry

            DebugLogEntry.objects.create(
                session=_session.model,
                event="bootstrap_skip",
                data={"exception": traceback.format_exc()},
            )

        # CUSTOM TOOLS
        if _session.tool_call_syntax == AgentToolCallSyntax.CUSTOM:
            allowed_tools: list[Any] = list(_session.allowedTools)
            if allowed_tools:
                tools_msg = "Available Tools (use syntax [call:tool_name(arg=val)]):\n"
                query_message = query.add_message(role=MessageRole.SYSTEM, content_type=MessageContentType.TEXT, content=tools_msg)
                for tool in allowed_tools:
                    if not tool.task_definition:
                        raise Exception("No task_definition should never happen")
                    query_message.add_part(
                        content_type=MessageContentType.TEXT,
                        content=(
                            f"Tool: {tool.task_definition.name}\n"
                            f"Description: {tool.description}\n"
                            f"Schema: {json.dumps(tool.function_schema)}\n"
                        ),
                    )

        # Walk the prev_message linked list from the trigger message backwards.
        # Stop at the first COMPACTION marker that already existed when this
        # session was forked.  A marker spliced into a parent's chain *after*
        # the fork sits behind the fork anchor with a newer pk — it is a later
        # mutation of a shared chain, not part of the fork's original context,
        # so skip it and keep walking.  Per-session fork points also handle
        # nested forks: each cross into another session establishes a fresh
        # cutoff from that level's anchor message.
        # Extended phase: when BOOTSTRAP messages exist in this session or any
        # ancestor session reachable through fork anchors, keep walking past
        # max_history_messages to collect them (the one-time bootstrap lives
        # at the start of the segment and slides outside the window in long
        # pre-compaction histories).  Bootstrap bytes are frozen, so the
        # prefix stays cache-hot while guidance is never silently dropped.
        # Chain order (not pk order) decides positions: bootstraps are
        # spliced at the front after creation, so their pks are newer than
        # their position.  Without bootstraps the walk stays window-bounded
        # as before.  Must never break context assembly.
        messages: list[Message] = []
        pinned_beyond_window: list[Message] = []
        fork_points: dict[int, int] = {}
        previous: Message | None = None
        current = message
        try:
            _window = _session.max_history_messages + 1
        except Exception:
            _window = 1
        try:
            ancestor_session_ids: set[int] = {sv.session.pk}
            _pid = sv.session.parent_session_id
            _seen_pids: set[int] = set()
            while _pid and _pid not in _seen_pids:
                _seen_pids.add(_pid)
                ancestor_session_ids.add(_pid)
                _pid = (
                    type(sv.session)
                    .objects.filter(pk=_pid)
                    .values_list("parent_session_id", flat=True)
                    .first()
                )
            _has_pins = Message.objects.filter(
                session_id__in=ancestor_session_ids,
                message_type=MessageType.BOOTSTRAP,
            ).exists()
        except Exception:
            ancestor_session_ids = {sv.session.pk}
            _has_pins = False
        while current:
            session_id = current.session_id
            if (
                session_id != sv.session.pk
                and session_id not in fork_points
                and previous is not None
            ):
                # ``previous`` is the hidden fork anchor that bridges this
                # session into the parent.  Its pk is the fork point: anything
                # with a newer pk was spliced into the parent after the fork.
                fork_points[session_id] = previous.pk
            cutoff = fork_points.get(session_id)
            if not current.hide_from_context and current.role != MessageRole.INFO:
                is_boundary = current.message_type == MessageType.COMPACTION
                # A compaction marker created after the fork is spliced into
                # the parent chain behind the anchor, so its pk is newer than
                # the fork point.  Ignore it as a boundary: the fork must still
                # see the history that existed when it was created.  Only
                # COMPACTION is filtered here — pinned bootstraps can also be
                # back-spliced with newer pks and must remain visible.
                late_boundary = is_boundary and cutoff is not None and current.pk > cutoff
                if not late_boundary:
                    if len(messages) < _window:
                        messages.append(current)
                    elif (
                        _has_pins
                        and current.message_type == MessageType.BOOTSTRAP
                        and getattr(current, "session_id", None) in ancestor_session_ids
                    ):
                        pinned_beyond_window.append(current)
                    if is_boundary:
                        break
            if len(messages) >= _window and not _has_pins:
                break
            previous = current
            current = current.prev_message
        # `messages` is newest-first; beyond-window pins were met going back,
        # i.e. already newest-first — append at the end (the reversal below
        # restores oldest-first order).
        messages.extend(pinned_beyond_window)
        
        cmessages: list[Any] = []
        fmessages = []
        skipped_tool_calls: list[int] = []
        _replay = reasoning_replay(_session.aimodel) if _session.aimodel else None
        for message in messages:
            query_message_parts: list[QueryMessagePart] = []
            tool_call_parts = []
            # pk order == part creation order; explicit ORDER BY so prompt
            # bytes are deterministic (undefined order per SQL, esp. MySQL).
            for part in message.parts.order_by("pk"):
                part: MessagePart
                if part.type == MessagePartType.REASONING:
                    # Keep reasoning only when the target offering replays it
                    # (derived policy), or this part carries native metadata
                    # (observed field / signed blocks / details) worth replaying.
                    _native = part.native or {}
                    if not ((_replay and _replay.echo) or _native):
                        continue
                tool_call = part.tool_call if part.type == MessagePartType.TOOLCALL else None
                # A user slash command's call backs the chat card only; it is
                # serialised as command text, not as a tool/response pair.
                if message.role != MessageRole.USER and tool_call is not None:
                    # Drop the whole pair — both the assistant `tool_calls`
                    # entry and the `role="tool"` response — when the call was
                    # cancelled/stopped/logic-failed or its result chain is
                    # still live.  Keeping either half produces an invalid
                    # prompt; faking a result would feed the model a partial
                    # outcome.  The one exception: a call that died with an
                    # unhandled exception stays in, rendered as an error tool
                    # response carrying the exception and a framework-bug
                    # hint (AgentTaskCall.exception_prompt_payload), so the
                    # model reports it instead of silently losing the turn.
                    if not tool_call.is_prompt_visible():
                        skipped_tool_calls.append(tool_call.pk)
                        continue
                    tool_call_parts.append(part)
                query_message_parts.append(QueryMessagePart(source_message_part=part))
            fmessages.append((message, query_message_parts,tool_call_parts))

        if skipped_tool_calls:
            try:
                from server.models.debug_log_entry import DebugLogEntry

                DebugLogEntry.objects.create(
                    session=_session.model,
                    event="tool_call_not_prompt_ready",
                    data={"taskcall_ids": skipped_tool_calls},
                )
            except Exception:
                # Observability must never turn a safe skip into a failed turn.
                pass

        # undo reverse order and assemble
        for fmessage in reversed(fmessages):
            message, query_message_parts, tool_call_parts = fmessage
            if query_message_parts:
                query_message = QueryMessage.objects.create(role=message.role, query=query, source_message=message)
                for i, query_message_part in enumerate(query_message_parts):
                    query_message_part.query_message = query_message
                    query_message_part.save()
                cmessages.append(query_message)

            if tool_call_parts:
                for tool_call_part in tool_call_parts:
                    qmsg = QueryMessage.objects.create(role="tool", query=query, source_message=message)
                    qmsg.add_part(source_message_part=tool_call_part)
                    cmessages.append(qmsg)

        messages = cmessages
        
        for index, message in enumerate(messages):
            # Internal re-save during context build — no view needs an event.
            message.save(publish=False)

        return query

    except Exception:
        from server.models.debug_log_entry import DebugLogEntry

        DebugLogEntry.objects.create(
            session=_session.model, event="exception", data={"exception": traceback.format_exc()}
        )
        raise
