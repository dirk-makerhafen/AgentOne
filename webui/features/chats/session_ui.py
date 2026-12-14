"""Chat/session UI helpers (thread, composer, usage, commands)."""

from __future__ import annotations

import logging

from django.urls import reverse

from server.models.message import Message
from server.models.sessions.session import SessionModel
from server.models.settings import ReasoningEffort
from webui.features.chats.parts.thread import (
    DEFAULT_LIMIT,
    build_thread,
    thread_paging_context,
)

log = logging.getLogger(__name__)

_RING_CIRCUMFERENCE = 2 * 3.141592653589793 * 9.75


def is_busy(session_model: SessionModel) -> bool:
    try:
        return bool(session_model.get_runtime().is_busy())
    except Exception:  # pylint: disable=broad-exception-caught
        return False


def session_context(
    session_model: SessionModel,
    limit: int = DEFAULT_LIMIT,
    around: int | None = None,
) -> dict:
    limit = max(1, min(int(limit), 2000))
    rows = build_thread(session_model, limit=limit, around_pk=around)
    context = {
        "session": session_model,
        "rows": rows,
        "toc_segments": compaction_segments(session_model),
        "sse_url": f"{reverse('webui:sse')}?scope=session:{session_model.pk}",
        # Thread fragments rendered directly (send, actions, legacy endpoints) should
        # return complete message content, not placeholders that fan out per child.
        "component_inline": True,
    }
    context.update(thread_paging_context(session_model, rows, limit, around))
    return context


def _fmt_tokens(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if number >= 10_000_000:
        return f"{number / 1_000_000:.0f}M"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.0f}k"
    return str(number)


def usage_summary(session_model: SessionModel) -> dict:
    try:
        usage = session_model.get_runtime().context_usage()
    except Exception:  # pylint: disable=broad-exception-caught
        return {}
    percent = float(usage.get("used_context_percent", 0) or 0)
    fraction = max(0.0, min(1.0, percent / 100.0))
    used = usage.get("used_context_tokens", 0) or 0
    window = usage.get("max_context_tokens", 0) or 0
    return {
        "used": used,
        "window": window,
        "percent": percent,
        "percent_label": f"{percent:.0f}%",
        "ring_offset": f"{_RING_CIRCUMFERENCE * (1.0 - fraction):.2f}",
        "ring_circumference": f"{_RING_CIRCUMFERENCE:.2f}",
        "used_label": _fmt_tokens(used),
        "window_label": _fmt_tokens(window) if window else "",
        "tokens_send": _fmt_tokens(usage.get("tokens_send", 0)),
        "tokens_received": _fmt_tokens(usage.get("tokens_received", 0)),
        "tokens_cached": _fmt_tokens(usage.get("tokens_cached", 0)),
        "tokens_reasoning": _fmt_tokens(usage.get("tokens_reasoning", 0)),
        "cache_hit_rate": usage.get("cache_hit_rate", 0) or 0,
        "reasoning_percent": usage.get("tokens_reasoning_percent", 0) or 0,
        "level": "high" if percent >= 85 else ("mid" if percent >= 60 else ""),
    }


def command_options(session_model: SessionModel) -> list[dict]:
    try:
        runtime = session_model.get_runtime()
    except Exception:  # pylint: disable=broad-exception-caught
        return []
    try:
        command_names = set(runtime.allowedCommandNames or [])
        tool_names = set(runtime.allowedToolNames or [])
        allowed_commands = list(runtime.allowedCommands or [])
        allowed_tools = list(runtime.allowedTools or [])
        versions = allowed_commands + allowed_tools
    except Exception:  # pylint: disable=broad-exception-caught
        return []

    options: list[dict] = []
    seen: set[str] = set()
    for version in versions:
        definition = getattr(version, "task_definition", None)
        name = getattr(definition, "name", "")
        if not name or name in seen:
            continue
        if name not in command_names and name not in tool_names:
            continue
        seen.add(name)
        options.append(
            {
                "name": name,
                "description": getattr(definition, "description", "") or "",
                "fields": _schema_fields(getattr(version, "function_schema", None)),
            }
        )
    options.sort(key=lambda item: item["name"])
    return options


def _schema_fields(schema) -> list[dict]:
    if not isinstance(schema, dict):
        return []
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fields: list[dict] = []
    for name, prop in properties.items():
        if not isinstance(prop, dict):
            prop = {}
        prop_type = prop.get("type", "string")
        fields.append(
            {
                "name": name,
                "type": prop_type,
                "input_type": "number" if prop_type in ("integer", "number") else "text",
                "required": name in required,
                "placeholder": prop.get("description", "") or "",
                "description": prop.get("description", "") or "",
                "enum": prop.get("enum") or [],
            }
        )
    return fields


def compaction_segments(session_model: SessionModel) -> list[dict]:
    from server.models.enums.message_enums import MessageType

    try:
        pks = list(
            Message.objects.filter(
                session=session_model,
                message_type=MessageType.COMPACTION,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    except Exception:  # pylint: disable=broad-exception-caught
        return []
    return [
        {"pk": pk, "label": f"Section {index + 1}", "index": index}
        for index, pk in enumerate(pks)
    ]


def composer_setup(session_model: SessionModel, runtime=None) -> dict:
    """Agent/workspace choices for a chat that has not started yet.

    These are *session* settings, not model settings, so the composer renders
    them below the input instead of inside the model picker.  Once the first
    message exists both are pinned: changing either re-pins the session version
    and throws away the prompt cache, so the controls simply disappear.
    """
    from server.models.agents.agent import AgentModel
    from server.models.workspace import WorkspaceModel

    context: dict = {
        "composer_setup_editable": False,
        "composer_agent_id": None,
        "composer_agent_name": "",
        "composer_agents": [],
        "composer_workspace_id": None,
        "composer_workspace_name": "",
        "composer_workspace_path": "",
        "composer_workspaces": [],
    }
    try:
        context["composer_setup_editable"] = not session_model.related_messages.exists()
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    if runtime is None:
        try:
            runtime = session_model.get_runtime()
        except Exception:  # pylint: disable=broad-exception-caught
            return context
    try:
        agent = runtime.agent.model
        context["composer_agent_id"] = agent.pk
        context["composer_agent_name"] = agent.name
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        # Only agents a human may actually pick: ``internal`` agents and
        # ``mixin`` bundles are framework plumbing, never chat targets.
        context["composer_agents"] = [
            agent
            for agent in AgentModel.objects.filter(
                is_archived=False, parent_agent__isnull=True
            )
            .select_related("latest_agent_version")
            .order_by("name")
            if agent.is_user_visible
        ]
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        workspace = runtime.workspace
        if workspace is not None:
            context["composer_workspace_id"] = workspace.pk
            context["composer_workspace_name"] = workspace.name
            context["composer_workspace_path"] = workspace.path
        context["composer_workspaces"] = list(
            WorkspaceModel.objects.order_by("name").only("pk", "name", "path")
        )
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return context


def composer_config(
    session_model: SessionModel,
    model_filter: str | None = None,
    search: str = "",
) -> dict:
    from runtime.routing.intent import FAILOVER_CHOICES
    from runtime.routing.scope_policy import effective_local_only, local_only_sources
    from runtime.session.aimodel_picker import model_groups, selectable_aimodels
    from server.models.providers.ai_model_offering import AiModelOffering

    if model_filter not in ("favorites", "free", "local", "all"):
        model_filter = None

    context: dict = {
        "composer_model": "",
        "composer_models": [],
        "composer_model_names": [],
        "composer_model_filter": model_filter or "favorites",
        "composer_model_filters": [
            ("favorites", "Favorites"),
            ("free", "Free"),
            ("local", "Local"),
            ("all", "All models"),
        ],
        "composer_has_favorites": False,
        "composer_model_favorite": False,
        "composer_provider": "",
        "composer_provider_id": None,
        "composer_key": "",
        "composer_route_label": "",
        "composer_route_pin": "",
        "composer_route_failover": "",
        "composer_route_failover_choices": FAILOVER_CHOICES,
        "composer_route_wait": 0,
        "composer_reasoning": ReasoningEffort.NONE,
        "composer_setup_editable": False,
        "composer_agent_id": None,
        "composer_agent_name": "",
        "composer_agents": [],
        "composer_workspace_id": None,
        "composer_workspace_name": "",
        "composer_workspace_path": "",
        "composer_workspaces": [],
        "composer_reasoning_label": "Default",
        "composer_reasoning_choices": [
            (value, "Default" if value == ReasoningEffort.NONE else label)
            for value, label in ReasoningEffort.choices
        ],
        "composer_local_only": False,
        "composer_local_only_sources": [],
    }
    try:
        runtime = session_model.get_runtime()
    except Exception:  # pylint: disable=broad-exception-caught
        return context
    # Agent/workspace live below the composer, not in the model picker.
    context.update(composer_setup(session_model, runtime))
    try:
        context["composer_local_only"] = bool(effective_local_only(runtime))
        context["composer_local_only_sources"] = local_only_sources(runtime)
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    if context["composer_local_only"]:
        # Local-only scopes never offer cloud routes, regardless of the
        # transient filter pill chosen in the picker.
        model_filter = "local"
        context["composer_model_filter"] = "local"
    try:
        current = runtime.aimodel
        context["composer_model"] = current.name if current is not None else ""
        if current is not None:
            context["composer_provider"] = getattr(
                getattr(current, "api_provider", None), "name", ""
            ) or ""
            context["composer_provider_id"] = getattr(current, "api_provider_id", None)
            context["composer_model_favorite"] = bool(
                getattr(getattr(current, "model", None), "is_favorite", False)
            )
        route = runtime.get_route()
        key = getattr(route, "api_key", None) if route is not None else None
        if key is not None:
            context["composer_key"] = key.comment or f"key {key.pk}"
        elif current is not None and getattr(
            getattr(current, "api_provider", None), "default_api_key", ""
        ):
            context["composer_key"] = "built-in"
        intent = runtime.route_intent()
        context["composer_route_label"] = intent.label
        context["composer_route_pin"] = intent.pin
        context["composer_route_failover"] = intent.failover
        context["composer_route_wait"] = intent.wait_seconds
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        has_favorites = AiModelOffering.objects.filter(
            enabled=True, model__is_favorite=True
        ).exists()
        context["composer_has_favorites"] = has_favorites
        if model_filter is None:
            context["composer_model_filter"] = "favorites" if has_favorites else "all"
        local_only = context["composer_local_only"]
        # The picker filters client-side, so render every selectable group once
        # and let the filter pills / search narrow the list without a roundtrip.
        # Compute the usable set once and share it with both consumers
        # (``model_groups`` used to rescan it internally).
        selectable = selectable_aimodels()
        groups = model_groups(
            search=search, local_only=local_only, selectable=selectable
        )
        usable_pairs = {
            (model.api_provider_id, model.name) for model in selectable
        }
        rows = []
        for group in groups:
            providers = []
            members = [
                member for member in group.members
                if not local_only or not getattr(member, "is_cloud", True)
            ]
            for member in sorted(members, key=lambda m: m.api_provider.name):
                if (member.api_provider_id, member.name) not in usable_pairs:
                    continue
                providers.append(
                    {
                        "pk": member.api_provider_id,
                        "name": member.api_provider.name,
                        "active": bool(
                            current is not None
                            and current.name == group.name
                            and current.api_provider_id == member.api_provider_id
                        ),
                    }
                )
            missing_count = sum(
                1
                for member in members
                if member.enabled
                and (member.api_provider_id, member.name) not in usable_pairs
            )
            rows.append(
                {
                    "name": group.name,
                    "favorite": group.is_favorite,
                    "free": group.is_free,
                    "local": any(not bool(m.is_cloud) for m in group.members),
                    "bars": group.bars,
                    "rank": group.rank,
                    "tier": group.tier,
                    "providers": providers,
                    "providers_text": " ".join(
                        member.api_provider.name for member in members
                    ),
                    "provider_count": len(members) if local_only else group.provider_count,
                    "missing_count": missing_count,
                }
            )
        context["composer_models"] = rows
        context["composer_model_names"] = [row["name"] for row in rows]
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        context["composer_reasoning"] = runtime.reasoning_effort or ReasoningEffort.NONE
        context["composer_reasoning_label"] = (
            "Default"
            if context["composer_reasoning"] == ReasoningEffort.NONE
            else dict(ReasoningEffort.choices).get(
                context["composer_reasoning"], context["composer_reasoning"]
            )
        )
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return context


def composer_state(session_model: SessionModel) -> dict:
    state = {
        "composer_busy": False,
        "composer_paused": bool(getattr(session_model, "is_paused", False)),
        "composer_mode": "send",
        "composer_queued": 0,
    }
    try:
        runtime = session_model.get_runtime()
    except Exception:  # pylint: disable=broad-exception-caught
        return state
    try:
        state["composer_busy"] = bool(runtime.is_busy())
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    if state["composer_busy"]:
        try:
            strategy = runtime.scheduler_strategy
        except Exception:  # pylint: disable=broad-exception-caught
            strategy = None
        if strategy == "interrupt":
            state["composer_mode"] = "interrupt"
        elif strategy == "merge":
            state["composer_mode"] = "steer"
        elif strategy == "parallel":
            state["composer_mode"] = "send"
        else:
            state["composer_mode"] = "queue"
    try:
        from server.models.enums.task_enums import TaskCallStatusDetail

        state["composer_queued"] = session_model.related_agent_task_calls.filter(
            status_detail=TaskCallStatusDetail.WAITING_QUEUE
        ).count()
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return state
