"""Sidebar data and component registration for the chats section."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from server.models.enums.message_enums import MessageType
from server.models.enums.session_enums import SessionType
from server.models.sessions.session import SessionModel

log = logging.getLogger(__name__)

SIDEBAR_LIMIT = 80
RECENT_SUBSESSION_WINDOW = timedelta(minutes=30)
MAX_INACTIVE_SUBSESSIONS = 5
SESSION_TREE_MAX_DEPTH = 8
_CHILD_SESSION_TYPES = (
    SessionType.SESSION,
    #SessionType.CRONJOB,
    #SessionType.SUBSESSION,
    #SessionType.SUBTASK_COMPACT,
    #SessionType.SUBTASK_DELEGATE,
)


def with_chat_turn_count(queryset):
    """Annotate a lifetime turn count based on the user messages in the chain.

    ``SessionModel.turn_count`` is the agent-loop counter for the *current*
    inbound message: it is reset when a new user message arrives and on
    stop/edit, so it is not a usable conversation-length signal.
    """
    return queryset.annotate(
        chat_turn_count=Count(
            "related_messages",
            filter=Q(related_messages__message_type=MessageType.USER_CHAT),
            distinct=True,
        )
    )


def sidebar_sessions(limit: int = SIDEBAR_LIMIT) -> list[SessionModel]:
    """Top-level user conversations, pinned first."""
    return list(
        with_chat_turn_count(
            SessionModel.objects.filter(
                parent_session__isnull=True,
                is_archived=False,
                session_type=SessionType.SESSION,
            )
        )
        .select_related(
            "latest_session_version__agent",
            "latest_session_version__workspace",
            "parent_project",
        )
        .order_by("-is_pinned", "-last_active_at", "-created_at")[:limit]
    )


def _visible_child_sessions(
    parents: list[SessionModel], include_archived: bool
) -> dict[int, list[SessionModel]]:
    ids = [parent.pk for parent in parents if parent.pk is not None]
    if not ids:
        return {}
    cutoff = timezone.now() - RECENT_SUBSESSION_WINDOW
    query = SessionModel.objects.filter(
        parent_session_id__in=ids,
        session_type__in=_CHILD_SESSION_TYPES,
    ).filter(Q(is_active=True) | Q(last_active_at__gte=cutoff))
    if not include_archived:
        query = query.filter(is_archived=False)
    query = query.select_related(
        "latest_session_version__agent",
        "latest_session_version__workspace",
        "parent_project",
    ).order_by("-created_at")

    grouped: dict[int, list[SessionModel]] = {}
    for child in query:
        grouped.setdefault(child.parent_session_id, []).append(child)

    result: dict[int, list[SessionModel]] = {}
    for parent_id, children in grouped.items():
        active = [child for child in children if child.is_active]
        inactive = [child for child in children if not child.is_active]
        inactive = sorted(
            inactive,
            key=lambda child: child.last_active_at or child.created_at,
            reverse=True,
        )[:MAX_INACTIVE_SUBSESSIONS]
        result[parent_id] = sorted(
            active + inactive,
            key=lambda child: child.created_at,
            reverse=True,
        )
    return result


def attach_session_children(
    sessions: list[SessionModel], include_archived: bool = False
) -> list[SessionModel]:
    def recurse(nodes: list[SessionModel], depth: int) -> None:
        for node in nodes:
            node.children = []
            node.tree_depth = depth
        if depth >= SESSION_TREE_MAX_DEPTH:
            return
        grouped = _visible_child_sessions(nodes, include_archived)
        for node in nodes:
            children = grouped.get(node.pk, [])
            node.children = children
            recurse(children, depth + 1)

    recurse(sessions, 0)
    return sessions


def flatten_session_tree(sessions: list[SessionModel]):
    for session in sessions:
        yield session
        yield from flatten_session_tree(getattr(session, "children", []) or [])


def visible_child_session_ids(parent_id: int, *, include_archived: bool) -> list[int]:
    cutoff = timezone.now() - RECENT_SUBSESSION_WINDOW
    query = SessionModel.objects.filter(
        parent_session_id=parent_id,
        session_type__in=_CHILD_SESSION_TYPES,
    ).filter(Q(is_active=True) | Q(last_active_at__gte=cutoff))
    if not include_archived:
        query = query.filter(is_archived=False)
    children = list(query.order_by("-created_at").values("pk", "is_active", "last_active_at", "created_at"))
    active = [c for c in children if c["is_active"]]
    inactive = [c for c in children if not c["is_active"]]
    inactive = sorted(
        inactive,
        key=lambda c: c["last_active_at"] or c["created_at"],
        reverse=True,
    )[:MAX_INACTIVE_SUBSESSIONS]
    selected = sorted(active + inactive, key=lambda c: c["created_at"], reverse=True)
    return [c["pk"] for c in selected]


def build_sidebar_context(request, project_id, ctx):
    from runtime.observable_queries.sessions import SessionObservables

    show_archived = request.GET.get("archived") == "1"
    query = (request.GET.get("q") or "").strip()
    observations = SessionObservables()
    result = observations.root(
        archived=show_archived,
        project_id=project_id,
        search=query or None,
    )
    ctx["sidebar_sessions"] = list(result.rows[:SIDEBAR_LIMIT])
    # Like chat-thread, the sidebar is a list container: inlining its rows on a
    # whole-container refetch (SSE reset/reconnect) avoids N placeholder loads.
    ctx["inline_children"] = True
    ctx["show_archived"] = show_archived
    ctx["archived_flag"] = "true" if show_archived else "false"
    ctx["q"] = query
    subagents = observations.active_subagent_count()
    ctx["subagent_count"] = subagents.value
    ctx["projects"] = ctx["sidebar_projects"]
    # The active/approval indicators are rendered and observed by each
    # chat-sidebar-session row (Query.session:<pk> / AgentTaskCall.session:<pk>).
    # The shared frame only needs the root list, the subagent badge and the
    # project names rendered by each row.
    ctx["sidebar_observable_keys"] = tuple(
        dict.fromkeys((*result.keys, *subagents.keys, "Project.root"))
    )


def sidebar_keys(context):
    return context.get(
        "sidebar_observable_keys",
        ("SessionModel.root@is_archived:false", "SessionModel@is_active:true", "Project.root"),
    )


def register_sidebar_component(section="chats"):
    from webui.core.components import register_section_sidebar

    register_section_sidebar(section, sidebar_keys)
