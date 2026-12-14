"""Chat UI components (thread, messages, composer, sidebar session rows)."""

from __future__ import annotations

from django.http import Http404

from runtime.observable_queries import subscribe
from webui.core.components import ComponentData, ComponentSpec, register


def _int(raw, default):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _terminal_query(query) -> bool:
    """WAITING is non-terminal: queued calls move WAITING -> ACTIVE -> result."""
    from server.models.queries.query import QueryStatus

    return query.status in (
        QueryStatus.SUCCESS,
        QueryStatus.FAILURE,
        QueryStatus.RATE_LIMITED,
    )


def _terminal_response(response) -> bool:
    """WAITING is non-terminal for responses as well (recovery resumes them)."""
    from server.models.queries.response import ResponseStatus

    return response.status in (ResponseStatus.SUCCESS, ResponseStatus.FAILURE)


def _session(pk: int):
    from server.models.sessions.session import SessionModel

    return SessionModel.objects.select_related(
        "latest_session_version__agent",
        "latest_session_version__agent__latest_agent_version",
        "latest_session_version__agent__latest_agent_version__agent_settings",
        "latest_session_version__pinned_agent_version",
        "latest_session_version__session_settings",
        "latest_session_version__workspace",
        "parent_project",
    ).get(pk=pk)


def _build_chat_header(request, pk, params):
    from webui.features.chats.views import _header_context

    session = _session(pk)
    context = _header_context(session)
    keys = [
        f"SessionModel:{pk}",
        f"Response.session:{pk}",
        f"AgentTaskCall.session:{pk}",
    ]
    # The context ring is sized from the one resolved model's context window,
    # not from every AiModel row.
    try:
        aimodel = session.get_runtime().aimodel
    except Exception:  # pylint: disable=broad-exception-caught
        # A session without a version has no model to observe; context_usage()
        # already degrades the same way.
        aimodel = None
    if aimodel is not None and aimodel.pk:
        keys.append(f"AiModel:{aimodel.pk}")
    # The header also renders the agent and project names.
    version = getattr(session, "latest_session_version", None)
    if version is not None and version.agent_id:
        keys.append(f"AgentModel:{version.agent_id}")
    if session.parent_project_id:
        keys.append(f"Project:{session.parent_project_id}")
    return ComponentData(context, tuple(keys))


def _build_chat_thread(request, pk, params):
    from webui.features.chats.parts.thread import (
        DEFAULT_LIMIT,
        build_thread,
        thread_paging_context,
    )

    # Subscribe before the thread query: keys are a pure function of the pk.
    subscribe(
        (
            f"Message.session:{pk}",
            f"Query.session:{pk}",
            f"Response.session:{pk}",
            f"SessionModel:{pk}",
        )
    )
    session = _session(pk)
    limit = _int(params.get("limit"), DEFAULT_LIMIT)
    limit = max(1, min(limit, 2000))
    around = _int(params.get("around"), None)
    rows = build_thread(session, limit=limit, around_pk=around)

    context = {
        "session": session,
        "rows": rows,
        # Inline child message/query/response components so a thread refetch (e.g.
        # SSE reset on reload) returns a complete thread in one response instead of
        # fanning out placeholders that must each load separately.
        "inline_children": True,
    }
    context.update(thread_paging_context(session, rows, limit, around))
    return ComponentData(
        context,
        (
            f"Message.session:{pk}",
            f"Query.session:{pk}",
            f"Response.session:{pk}",
            f"SessionModel:{pk}",
        ),
    )


def _build_chat_cards(request, pk, params):
    """The status cards under the thread.

    Kept separate from ``chat-thread`` so a task-call status update only swaps
    the cards instead of re-rendering (and potentially replacing) the whole
    conversation.  Message rows update their own tool cards from
    ``AgentTaskCall:<pk>`` keys.
    """
    from webui.features.chats.parts.cards import build_chat_cards

    subscribe(
        (
            f"AgentTaskCall.session:{pk}",
            f"SessionModel:{pk}",
            "ApiProvider",
            "ApiKey",
            "AiModel",
            f"SessionRoute.session:{pk}",
        )
    )
    session = _session(pk)
    return ComponentData(
        {"session": session, "cards": build_chat_cards(session)},
        (
            f"AgentTaskCall.session:{pk}",
            # The turn-limit card reads SessionModel.unattended_turn_count,
            # which is bumped/reset with no matching call event.
            f"SessionModel:{pk}",
            # build_chat_cards() renders provider/key/model details for parked
            # calls, including their rate-limit state.
            "ApiProvider",
            "ApiKey",
            "AiModel",
            # Failover only touches the mutable route row; push the updated
            # provider/key/attempt trace without a settings version swap.
            f"SessionRoute.session:{pk}",
        ),
    )


def _build_chat_message(request, pk, params):
    from runtime.observable_queries.conversation import MessageObservables
    from webui.features.chats.parts.thread import _message_row

    subscribe((f"Message:{pk}", f"MessagePart.message:{pk}"))
    # Inline thread renders hand over the Row _build_rows already built from
    # its prefetched messages/parts; use it instead of re-querying the row.
    prebuilt = params.get("_row")
    if prebuilt is not None and getattr(prebuilt.obj, "pk", None) == pk:
        message = prebuilt.obj
        row = prebuilt
        session = params.get("_session") or message.session
        keys = [f"Message:{pk}", f"MessagePart.message:{pk}"]
    else:
        result = MessageObservables().by_pk(pk)
        if not result.rows:
            raise Http404(f"no message {pk}")
        message = result.rows[0]
        row = _message_row(message)
        session = message.session
        keys = [*result.keys, f"MessagePart.message:{pk}"]
    # The message footer renders the linked response's status and token count.
    if message.response_id:
        keys.append(f"Response:{message.response_id}")
    # Tool-call state is deliberately NOT a dependency of this component: a
    # running tool's sub-task events would otherwise replace the entire message
    # row (body, thinking, every card).  The live detail pane inside each tool
    # card subscribes to ``AgentTaskCall:<call pk>`` instead; register those
    # keys here because the trigger lives on a plain element in the template,
    # not on a component wrapper.  They are registered, not returned.
    if session.is_active:
        subscribe(
            f"AgentTaskCall:{tool['pk']}" for tool in row.tools if tool.get("pk")
        )
    return ComponentData(
        # ``live`` gates the raw tool-card SSE trigger: an immutable message
        # must not keep observing its call after the session has ended.
        {"row": row, "session": session, "live": session.is_active},
        tuple(keys),
        immutable=not session.is_active,
        reset=False,
    )


def _build_chat_query(request, pk, params):
    from runtime.observable_queries.conversation import (
        QueryObservables,
        ResponseObservables,
    )
    from runtime.query_failures import query_failure
    from webui.features.chats.parts.thread import Row

    subscribe((f"Query:{pk}", f"Response.query:{pk}"))
    # Inline thread renders hand over the Row _build_rows already built.
    prebuilt = params.get("_row")
    if prebuilt is not None and getattr(prebuilt.obj, "pk", None) == pk:
        query = prebuilt.obj
        response = prebuilt.response
        row = prebuilt
        session = params.get("_session") or query.session
        keys = (f"Query:{pk}", f"Response.query:{pk}")
    else:
        query_result = QueryObservables().by_pk(pk)
        if not query_result.rows:
            raise Http404(f"no query {pk}")
        query = query_result.rows[0]
        response_result = ResponseObservables().by_query(pk)
        response = response_result.rows[-1] if response_result.rows else None
        row = Row("query", query, response=response)
        session = query.session
        keys = tuple(dict.fromkeys((*query_result.keys, *response_result.keys)))
    return ComponentData(
        {"row": row, "session": session, "failure": query_failure(query, response)},
        keys,
        immutable=_terminal_query(query),
        reset=False,
    )


def _build_chat_response(request, pk, params):
    from runtime.observable_queries.conversation import ResponseObservables
    from webui.core.markdown import render_markdown
    from webui.features.chats.parts.thread import Row

    subscribe((f"Response:{pk}",))
    # Inline thread renders hand over the Row _build_rows already built.
    prebuilt = params.get("_row")
    if prebuilt is not None and getattr(prebuilt.obj, "pk", None) == pk:
        response = prebuilt.obj
        row = prebuilt
        session = params.get("_session") or response.session
        keys = (f"Response:{pk}",)
    else:
        result = ResponseObservables().by_pk(pk)
        if not result.rows:
            raise Http404(f"no response {pk}")
        response = result.rows[0]
        row = Row(
            "response",
            response,
            body_html=render_markdown(response.content or ""),
            reasoning=response.reasoning or "",
        )
        session = response.session
        keys = result.keys
    return ComponentData(
        {"row": row, "session": session},
        keys,
        immutable=_terminal_response(response),
        reset=False,
    )


def _build_chat_toc(request, pk, params):
    from webui.features.chats.session_ui import compaction_segments

    subscribe((f"Message.session:{pk}",))
    session = _session(pk)
    return ComponentData(
        {"session": session, "toc_segments": compaction_segments(session)},
        (f"Message.session:{pk}",),
    )


def _build_chat_composer(request, pk, params):
    from webui.core.layout import send_key
    from webui.features.chats.session_ui import command_options, composer_state

    session = _session(pk)
    context = {"session": session, "send_key": send_key(), "commands": command_options(session)}
    # Assistant rightbar panels don't expose the model/reasoning selectors —
    # those are managed by the framework.
    context["composer_config_visible"] = not params.get("from_assistant")
    if context["composer_config_visible"]:
        from webui.features.chats.session_ui import composer_config
        context.update(composer_config(session))
        if context.get("composer_setup_editable"):
            # The agent/workspace strip below the composer listens for message
            # events so it can remove itself after the first turn.  Register the
            # key without returning it: returning it would make the whole
            # composer wrapper refetch on every message and replace the draft.
            subscribe((f"Message.session:{pk}",))
    context.update(composer_state(session))
    return ComponentData(context)


def _build_chat_panel(request, pk, params):
    from webui.features.chats.views import _panel_context

    session = _session(pk)
    tab = params.get("tab") or "details"
    context = _panel_context(session, tab, request)
    return ComponentData(context)


def _visible_child_session_ids(parent_id: int, *, include_archived: bool) -> list[int]:
    from webui.features.chats.sidebar import visible_child_session_ids

    return visible_child_session_ids(parent_id, include_archived=include_archived)


def _build_chat_sidebar_session(request, pk, params):
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.project import Project
    from server.models.queries.query import Query, QueryStatus
    from server.models.sessions.session import SessionModel
    from server.models.tasks.agent_task_call import AgentTaskCall
    from webui.features.chats.sidebar import SESSION_TREE_MAX_DEPTH, with_chat_turn_count

    subscribe(
        (
            f"SessionModel:{pk}",
            f"Message.session:{pk}",
            f"Query.session:{pk}",
            f"AgentTaskCall.session:{pk}",
            "Project.root",
        )
    )
    session = (
        with_chat_turn_count(
            SessionModel.objects.select_related(
                "latest_session_version__agent",
                "latest_session_version__workspace",
                "parent_project",
            )
        )
        .get(pk=pk)
    )
    active_id = _int(params.get("active"), None)
    section = params.get("section") or "chats"
    archived = str(params.get("archived", "")).lower() in ("1", "true", "yes")
    depth = max(0, _int(params.get("depth"), 0))
    session.tree_depth = depth

    is_streaming = Query.objects.filter(
        session_version__session_id=pk, status=QueryStatus.ACTIVE
    ).exists() or AgentTaskCall.objects.filter(session_id=pk).exclude(status=TaskCallStatus.ENDED).exists()
    needs_approval = AgentTaskCall.objects.filter(
        session_id=pk,
        requires_approval=True,
        status_detail=TaskCallStatusDetail.HALTED_APPROVAL,
    ).exists()

    child_depth = depth + 1
    child_pks = []
    if child_depth <= SESSION_TREE_MAX_DEPTH:
        child_pks = _visible_child_session_ids(pk, include_archived=archived)

    context = {
        "s": session,
        "active_id": active_id,
        "section": section,
        "archived": archived,
        "is_streaming": is_streaming,
        "needs_approval": needs_approval,
        "projects": list(Project.objects.order_by("name")),
        "child_pks": child_pks,
        "child_depth": child_depth,
    }
    keys = [
        f"SessionModel:{pk}",
        f"Message.session:{pk}",
        f"Query.session:{pk}",
        f"AgentTaskCall.session:{pk}",
        f"SessionModel.parent_session:{pk}@is_archived:{'true' if archived else 'false'}",
        # The project dropdown lists every project; Project.root fires on any
        # Project write, so one shared key covers all rows without the bare key.
        "Project.root",
    ]
    # Only this row's workspace/agent are rendered (color, name). Watching the
    # bare model keys made every row refetch on any workspace/agent write.
    version = getattr(session, "latest_session_version", None)
    workspace_id = getattr(version, "workspace_id", None)
    agent_id = getattr(version, "agent_id", None)
    if workspace_id:
        keys.append(f"WorkspaceModel:{workspace_id}")
    if agent_id:
        keys.append(f"AgentModel:{agent_id}")
    return ComponentData(context, tuple(keys), reset=False)


def _card_call(pk: int):
    """Load one call (and its observable keys) with everything a tool card renders.

    ``parent_taskrun`` is needed so the sub-call flow can walk the tree in
    depth-first order without an N+1 query per row.
    """
    from runtime.observable_queries.conversation import TaskCallObservables

    result = TaskCallObservables().by_pk(pk)
    if not result.rows:
        raise Http404(f"no task call {pk}")
    return result.rows[0], result.keys


def _call_is_live(call) -> bool:
    return bool(getattr(getattr(call, "session", None), "is_active", False))


def _build_chat_tool_summary(request, pk, params):
    """The tool card's summary row (name, status, sub-task chip, duration)."""
    subscribe((f"AgentTaskCall:{pk}",))
    from webui.features.chats.parts.thread import _tool_entry_for_call

    call, keys = _card_call(pk)
    return ComponentData(
        {"part": _tool_entry_for_call(call)},
        keys,
        immutable=not _call_is_live(call),
    )


def _build_chat_tool_subcalls(request, pk, params):
    """The live sub-task flow inside an expanded tool card."""
    subscribe((f"AgentTaskCall:{pk}",))
    from webui.features.chats.parts.thread import build_call_subcalls

    call, keys = _card_call(pk)
    full = str(params.get("full", "")).lower() in ("1", "true", "yes")
    return ComponentData(
        build_call_subcalls(call, full=full),
        keys,
        immutable=not _call_is_live(call),
    )


def register_chat_components():
    register(ComponentSpec("chat-header", "chats/parts/header.html", _build_chat_header))
    register(ComponentSpec("chat-thread", "chats/parts/thread.html", _build_chat_thread))
    register(ComponentSpec("chat-cards", "chats/parts/cards.html", _build_chat_cards))
    register(ComponentSpec("chat-message", "chats/parts/message.html", _build_chat_message))
    register(ComponentSpec("chat-tool-summary", "chats/parts/tool_summary.html", _build_chat_tool_summary))
    register(ComponentSpec("chat-tool-subcalls", "chats/parts/tool_subcalls.html", _build_chat_tool_subcalls))
    register(ComponentSpec("chat-query", "chats/parts/query.html", _build_chat_query))
    register(ComponentSpec("chat-response", "chats/parts/response.html", _build_chat_response))
    register(ComponentSpec("chat-toc", "chats/parts/toc.html", _build_chat_toc))
    register(ComponentSpec("chat-composer", "chats/parts/composer.html", _build_chat_composer))
    register(ComponentSpec("chat-panel", "chats/rightbar.html", _build_chat_panel))
    register(ComponentSpec("chat-sidebar-session", "chats/parts/sidebar_session.html", _build_chat_sidebar_session))
