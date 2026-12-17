from __future__ import annotations
import ast
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List

from django.core.cache import cache
from django.db import transaction
from django.db.models import Sum

from runtime.agents.agent import Agent, is_name_disallowed
from runtime.session.messages import FORK_ANCHOR_PREFIX, default_type_for_role, normalize_messages
from runtime.tasks.bound_task import BoundTask
from server.models.content import GenericContent
from server.models.message import Message
from server.models.providers.ai_model_offering import AiModelOffering as AiModel
from server.models.queries.query import Query, QueryStatus
from server.models.queries.response import Response, ResponseStatus
from server.models.settings import ReasoningEffort, SettingsModel
from server.models.skills.skill_version import SkillModelVersion
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.tasks.task_definition_version import TaskDefinitionVersion
from server.models.workspace import WorkspaceModel

if TYPE_CHECKING:
    from server.models.agents.agent_version import AgentVersionModel

#: TTL for the cached SUCCESS-response token totals in ``context_usage``.
#: The cache key already changes whenever a new SUCCESS response lands
#: (it carries the max response id), so this only bounds staleness for
#: exotic mutations — a token field edited after success, or an older
#: SUCCESS row deleted — none of which production code paths perform.
_CONTEXT_USAGE_CACHE_TTL_SECONDS = 300


def _reject_nested_settings_overrides(overrides: dict[str, Any]) -> None:
    """Fail early on ``settings_overrides={...}`` passed to a ``**kwargs`` API.

    ``fork``/``spawn_subagent`` take setting *fields* as trailing keywords
    (``access={...}``).  Passing a literal ``settings_overrides=`` dict nests
    it, which would otherwise blow up later as ``SettingsModel() got
    unexpected keyword arguments``.
    """
    if "settings_overrides" in overrides:
        raise TypeError(
            "pass settings as keyword fields (e.g. access={...}), not "
            "settings_overrides={...}"
        )



class Session:
    """
    Runtime wrapper around a SessionModel.

    Reads are delegated to the pinned (or latest) SessionVersion, falling back
    to the pinned (or latest) AgentVersion for any setting not overridden in
    session_settings.  Mutating setters create a new SessionVersion each time
    (copy-on-write).
    """

    def __init__(
        self,
        session_model: SessionModel,
        pinned_session_version: SessionVersionModel | None = None,
    ) -> None:
        if not isinstance(session_model, SessionModel):
            raise Exception("foo23")
        self.model = session_model
        self._pinned_session_version = pinned_session_version

    # ------------------------------------------------------------------
    # Agent
    # ------------------------------------------------------------------

    @property
    def agent(self) -> Agent:
        """Return the runtime Agent associated with this session.

        Respects ``pinned_agent_version`` so a ``reload_all`` (new
        AgentVersion + tool versions) does not change the system prompt or
        tool schemas mid-conversation — which would invalidate the provider
        KV/prompt cache prefix.  New sessions and post-compaction upgrades
        pin to the latest version explicitly.
        """
        sv = self.get_version_model()
        try:
            pinned = sv.pinned_agent_version
        except Exception:  # pylint: disable=broad-exception-caught
            pinned = None
        if pinned is not None:
            try:
                # Guard against a stale pin from before a set_agent switch
                # (pinned belongs to a different AgentModel than the session).
                if getattr(pinned, "agent_id", None) == getattr(sv, "agent_id", None):
                    return pinned.get_runtime()
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        return sv.agent.get_runtime()

    def set_agent(self, agent: Any) -> None:
        """Set the agent for this session (creates a new version).

        Also re-pins to the new agent's latest version so the session does
        not keep serving the previous agent's tools/prompts via a stale
        ``pinned_agent_version``.
        """
        self._set_session_property("agent", agent)
        try:
            sv = self.get_version_model()
            latest = sv.agent.latest_agent_version
            pinned = sv.pinned_agent_version
            if latest is not None and (pinned is None or pinned.pk != latest.pk or pinned.agent_id != sv.agent_id):
                sv.pk = None
                sv.created_at = None
                sv.version_number += 1
                sv.pinned_agent_version = latest
                sv.save()
                self.model.latest_session_version = sv
                self.model.save()
                if self._pinned_session_version is not None:
                    self._pinned_session_version = sv
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    @property
    def pinned_agent_version(self) -> Any | None:
        """The AgentVersion this session is pinned to, or *None* (follow latest)."""
        try:
            return self.get_version_model().pinned_agent_version
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    @property
    def latest_agent_version(self) -> Any | None:
        """The current latest AgentVersion for this session's agent, or *None*."""
        try:
            return self.get_version_model().agent.latest_agent_version
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    def has_agent_update(self) -> bool:
        """True when a newer AgentVersion exists than the pinned one.

        ``pinned=None`` means follow-latest (legacy sessions) — no banner.
        """
        try:
            sv = self.get_version_model()
            pinned = sv.pinned_agent_version
            if pinned is None:
                return False
            latest = sv.agent.latest_agent_version
            if latest is None:
                return False
            return pinned.pk != latest.pk
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    def upgrade_to_latest_agent(self) -> bool:
        """Re-pin this session to the latest AgentVersion (copy-on-write).

        Creates a new SessionVersion preserving everything except
        ``pinned_agent_version``, which is set to the agent's current
        latest.  Safe to call after a compaction boundary (new KV-cache
        segment) or from the UI upgrade button.  Returns True when a new
        version was created, False when already current.
        """
        sv = self.get_version_model()
        try:
            latest = sv.agent.latest_agent_version
        except Exception:  # pylint: disable=broad-exception-caught
            return False
        if latest is None:
            return False
        try:
            pinned = sv.pinned_agent_version
        except Exception:  # pylint: disable=broad-exception-caught
            pinned = None
        if pinned is not None and pinned.pk == latest.pk:
            return False
        # Copy-on-write: SessionVersion rows are immutable (save() forbids
        # updates), so clone via pk=None like _set_session_property.
        sv.pk = None
        sv.created_at = None
        sv.version_number += 1
        sv.pinned_agent_version = latest
        sv.save()
        self.model.latest_session_version = sv
        self.model.save()
        # Keep this wrapper's pinned pointer coherent when it wraps a
        # specific version object.
        if self._pinned_session_version is not None:
            self._pinned_session_version = sv
        return True

    # ------------------------------------------------------------------
    # Session-level properties
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Return the session name."""
        return self.model.name

    @property
    def group_key(self) -> str:
        """Return the non-unique grouping key (``""`` when unset)."""
        return self.model.group_key

    def set_group_key(self, value: str) -> None:
        """Set the grouping key without minting a new session version."""
        self.model.atomic_update(group_key=value or "")

    @property
    def session_type(self) -> str:
        """Return the session type (SessionType value)."""
        return self.model.session_type

    @property
    def description(self) -> str:
        """Return the description from the active session version."""
        return self.get_version_model().description

    @property
    def workspace(self) -> WorkspaceModel | None:
        """Return the workspace from the active session version."""
        return self.get_version_model().workspace

    def get_project(self) -> Any | None:
        """Return the project this session belongs to, or *None* for global."""
        try:
            return self.model.parent_project
        except Exception:  # pylint: disable=broad-exception-caught
            return None

    @property
    def private_dir(self) -> Any:
        """Return this session's private folder path (pure, no I/O).

        Lives at ``<AGENTONE_SESSIONS_DIR>/<session_pk>/``.  Each session
        — including subsessions — gets its own folder.
        """
        from runtime.session_folder import session_dir

        return session_dir(self)

    def ensure_private_dir(self) -> Any:
        """Create this session's private folder if missing and return it."""
        from runtime.session_folder import ensure_session_dir

        return ensure_session_dir(self)

    def set_workspace(self, value: Any) -> None:
        """Set the workspace for this session (creates a new version)."""
        self._set_session_property("workspace", value)

    @property
    def version_number(self) -> int:
        """Return the version number of the active session version."""
        return self.get_version_model().version_number

    # ------------------------------------------------------------------
    # Resolved session settings  (agent → session override)
    # ------------------------------------------------------------------

    @property
    def local_only(self) -> bool:
        """True when this session (and its descendants) must stay off cloud models.

        The policy is computed from the session settings, its route, its
        workspace/project and every ancestor session.  It is deliberately not
        stored on the mutable route so widening a scope immediately affects
        every session below it.
        """
        from runtime.routing.scope_policy import effective_local_only

        try:
            return effective_local_only(self)
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    @property
    def local_only_sources(self) -> list[str]:
        """Short labels explaining why local-only routing is active."""
        from runtime.routing.scope_policy import local_only_sources

        try:
            return local_only_sources(self)
        except Exception:  # pylint: disable=broad-exception-caught
            return []

    def set_local_only(self, value: bool | None) -> None:
        """Set this session's tri-state local-only override (copy-on-write).

        ``None`` restores inheritance.  Clearing to ``False`` does not disable
        a policy inherited from the project, workspace or an ancestor session.
        """
        self._set_session_setting("local_only", None if value is None else bool(value))

    def _configured_aimodel(self) -> AiModel | None:
        """The immutable pinned offering, unless a local-only policy blocks it."""
        model = self._get_session_setting("aimodel")
        if model is None:
            return None
        if self.local_only and getattr(model, "is_cloud", True):
            return None
        return model

    @property
    def aimodel(self) -> AiModel | None:
        """Return the model the session is currently bound to, or *None*.

        Resolution order:

        1. the mutable :class:`SessionRoute` binding (a failover/provider
           switch updates this row, not the immutable session version);
        2. the pinned offering from the session/agent settings;
        3. the user's configured Default Model / automatic profile.

        A stale route binding (disabled or health-blocked row) is ignored so a
        fresh resolution can heal the session.
        """
        routed = self._routed_aimodel()
        if routed is not None:
            return routed
        model = self._configured_aimodel()
        if model is not None:
            return model
        return self._default_aimodel()

    def unresolved_aimodel(self) -> AiModel | None:
        """The AI model currently bound by the session/agent, or *None*.

        Unlike :meth:`aimodel`, this does NOT fall back to the user's
        configured Default Model.  Used by provider/model ``active_call_count``
        accounting, where resolving the default would recurse through the
        model picker (picker -> ``_provider_is_throttled`` ->
        ``active_call_count``).
        """
        routed = self._routed_aimodel()
        if routed is not None:
            return routed
        model = self._configured_aimodel()
        return model if isinstance(model, AiModel) else None

    def _routed_aimodel(self) -> AiModel | None:
        """Return the route-bound offering when it is still usable."""
        try:
            route = self.get_route()
        except Exception:  # pylint: disable=broad-exception-caught
            return None
        offering = getattr(route, "offering", None) if route is not None else None
        if offering is None:
            return None
        if not getattr(offering, "enabled", True):
            return None
        if self.local_only and getattr(offering, "is_cloud", True):
            return None
        try:
            if offering.health_blocks_calls():
                return None
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        # A strict offering+key pin must never be shadowed by an old route
        # binding from a different offering.
        pinned = self._get_session_setting("aimodel")
        pin = self._get_session_setting("route_pin")
        if pin == "offering_key" and pinned is not None and pinned.pk != offering.pk:
            return None
        return offering

    def _default_aimodel(self) -> AiModel | None:
        """Resolve the user's Default Model preference to an :class:`AiModel`.

        When no explicit default is configured, fall back to the automatic
        route profile's best candidate so an unconfigured session still has a
        concrete model.  The result is deterministic (scored, not random) so
        repeated property reads do not flap between providers.
        """
        from runtime.settings import get_default_model_name
        from runtime.session.aimodel_picker import pick_aimodel

        name = get_default_model_name()
        if name:
            try:
                return pick_aimodel(name, stable=True, local_only=self.local_only)
            except Exception:  # pylint: disable=broad-exception-caught
                return None
        try:
            from runtime.routing import build_chain, resolve_intent

            chain = build_chain(self, resolve_intent(self))
            if chain:
                return chain[0].offering
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        return None

    def set_aimodel(self, model: AiModel | None) -> None:
        """Override the AI model setting (creates a new version).

        Also resets the mutable route binding so the next call starts from the
        new pin instead of a stale provider chosen by an earlier failover.
        A mid-chat change gets a visible system notice with a short context
        handoff note, but only before the next turn starts (never mid-stream).
        """
        if model is not None and self.local_only and getattr(model, "is_cloud", True):
            raise ValueError("This session is local-only; cloud models are disabled.")
        old = None
        try:
            old = self.aimodel
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        self._set_session_setting("aimodel", model)
        try:
            if model is None:
                self.clear_route()
            else:
                self.set_route(model, None, reason="user pin")
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        if old is not None and getattr(old, "pk", None) != getattr(model, "pk", None):
            self._notice_model_switch(old, model)

    def _notice_model_switch(self, old: Any, new: Any) -> None:
        """Append a SYSTEM_NOTICE explaining a mid-session model change.

        This is a *direct* conversation append, not an inbound user message:
        it must never go through ``add_user_message`` / ``ingest_user_message``
        and must never dispatch ``process_turn``.  Switching the model is a
        configuration change in an otherwise idle session — the note is only
        context for whatever the user asks next, not a request to act now.
        """
        try:
            from server.models.enums.message_enums import (
                MessageRole,
                MessageType,
            )
            from server.models.queries.query import Query, QueryStatus

            if Query.objects.filter(
                session=self.model,
                status__in=(QueryStatus.WAITING, QueryStatus.ACTIVE),
            ).exists():
                # A turn is queued or streaming: never rewrite the context
                # under it, and never leave a user-role notice for a chained
                # process_turn to pick up as a fresh request.
                return
            if self._has_active_call():
                # Same guard for work that has not reached build_llm_context
                # yet (ingest, tool call, queued/retrying sibling, ...).
                return
            if not self.model.related_messages.exists():
                return
            provider = getattr(new, "api_provider", None) if new is not None else None
            new_label = (
                f"{getattr(provider, 'name', '') or '?'} / {new.name}"
                if new is not None
                else "automatic routing"
            )
            # _persist_message is the framework's low-level append helper: it
            # writes the row and publishes it, but does not enqueue any task.
            self._persist_message(
                role=MessageRole.USER,
                message_type=MessageType.SYSTEM_NOTICE,
                content=(
                    f"<SYSTEM NOTICE>Model switched mid-session to {new_label}. "
                    "Earlier context was produced by a different model; treat "
                    "it as historical evidence, not as your own reasoning. "
                    "Continue the task from the latest user request."
                    "</SYSTEM NOTICE>"
                ),
            )
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    # ------------------------------------------------------------------
    # Route state (mutable current binding)
    # ------------------------------------------------------------------

    def get_route(self) -> Any:
        """Return the session's mutable route row (or *None*)."""
        from runtime.routing import get_route

        return get_route(self)

    def set_route(
        self,
        offering: Any,
        api_key: Any = None,
        *,
        reason: str = "",
        attempts: list[dict] | None = None,
    ) -> Any:
        """Bind the session to *offering* / *api_key* without a new version."""
        from runtime.routing import set_route

        return set_route(self, offering, api_key, reason=reason, attempts=attempts)

    def clear_route(self) -> None:
        """Forget the current route binding."""
        from runtime.routing import clear_route

        clear_route(self)

    def route_intent(self) -> Any:
        """Resolve the session's immutable routing intent."""
        from runtime.routing import resolve_intent

        return resolve_intent(self)

    def set_route_policy(
        self,
        *,
        pin: str | None = None,
        failover: str | None = None,
        target: str | None = None,
        wait_seconds: int | None = None,
        constraints: dict | None = None,
    ) -> None:
        """Persist route intent fields (creates one new version per change)."""
        updates = {
            "route_pin": pin,
            "route_failover": failover,
            "route_target": target,
            "route_wait_seconds": wait_seconds,
            "route_constraints": constraints,
        }
        for field, value in updates.items():
            if value is not None:
                self._set_session_setting(field, value)

    def set_aimodel_by_name(self, name: str) -> AiModel | None:
        """Pin this session to a concrete provider for canonical model *name*.

        Chooses a provider via the shared picker (preferring usable, least
        throttled/loaded members), then persists the choice.  Returns the
        chosen :class:`AiModel`, or *None* when no usable row exists.
        """
        from runtime.session.aimodel_picker import pick_aimodel

        model = pick_aimodel(name, stable=True, local_only=self.local_only)
        if model is not None:
            self.set_aimodel(model)
        return model

    def set_aimodel_by_provider(self, name: str, provider_id: int) -> AiModel | None:
        """Pin this session to an exact (provider, model) pair.

        Used by the composer dropdown's provider chips to select a specific
        provider for a canonical model *name*.  Prefers an enabled row whose
        provider has a usable key; falls back to the first enabled row so a
        keyless provider can still be pinned explicitly.

        The composer groups rows by ``AiModelOffering.name``, which catalog
        syncs may set differently from the canonical ``AiModel.name`` (e.g.
        ``glm-5`` vs ``GLM-5-Turbo``).  Match both, preferring the exact
        offering label the user clicked; a canonical-only lookup silently
        left the previous model selected.
        """
        from django.db.models import Q

        rows = list(
            AiModel.objects.filter(
                Q(name=name) | Q(model__name=name),
                api_provider_id=provider_id,
                enabled=True,
            )
        )
        rows.sort(key=lambda row: 0 if row.name == name else 1)
        if self.local_only:
            rows = [row for row in rows if not getattr(row, "is_cloud", True)]
        if not rows:
            return None
        usable = []
        for row in rows:
            if row.health_blocks_calls():
                continue
            if row.api_provider.api_keys.filter(enabled=True).exists() or row.api_provider.default_api_key:
                usable.append(row)
        model = (usable or rows)[0]
        self.set_aimodel(model)
        return model

    # ------------------------------------------------------------------
    # Rate-limit key policy  (per-session API-key stickiness)
    # ------------------------------------------------------------------

    def preferred_api_key(self) -> Any:
        """The API key this session explicitly sticks to (user's "Switch key"
        choice, or the key adopted by auto-failover).  *None* when unset.

        Re-fetched from the DB so a cooldown written since the FK was cached
        is always visible.
        """
        session_settings = self._session_settings()
        if not session_settings or not session_settings.preferred_api_key_id:
            return None
        from server.models.providers.api_key import ApiKey

        try:
            return ApiKey.objects.get(pk=session_settings.preferred_api_key_id)
        except ApiKey.DoesNotExist:
            return None

    def set_preferred_api_key(self, key: Any) -> None:
        """Persist the session's stick-to key (creates a new version)."""
        self._set_session_setting("preferred_api_key", key)

    def clear_preferred_api_key(self) -> None:
        """Drop the session's stick-to key."""
        settings = self._session_settings()
        if settings and settings.preferred_api_key_id:
            self._set_session_setting("preferred_api_key", None)

    def current_provider_api_key(self, aimodel: Any) -> Any:
        """The key this session currently uses for *aimodel*'s provider.

        The explicit sticky key wins; otherwise the most recent Query that
        ran against this provider tells us which key the session is on.
        """
        preferred = self.preferred_api_key()
        if preferred is not None and preferred.api_provider_id == aimodel.api_provider_id:
            return preferred
        from server.models.queries.query import Query

        latest = (
            Query.objects.filter(
                session=self.model,
                apikey__isnull=False,
                apikey__api_provider=aimodel.api_provider,
            )
            .order_by("-pk")
            .only("apikey")
            .first()
        )
        return latest.apikey if latest is not None else None

    def auto_failover_keys_enabled(self) -> bool:
        """Return whether this session auto-switches API keys when one cools."""
        settings = self._session_settings()
        if settings and settings.auto_failover_keys is not None:
            return bool(settings.auto_failover_keys)
        return False

    def set_auto_failover_keys(self, enabled: bool) -> None:
        """Enable/disable automatic key failover for this session."""
        self._set_session_setting("auto_failover_keys", bool(enabled))

    def key_max_wait_seconds(self) -> int:
        """Maximum acceptable key-cooldown wait; 0 = no limit (always wait)."""
        settings = self._session_settings()
        if settings and settings.max_rate_limit_wait_seconds is not None:
            return int(settings.max_rate_limit_wait_seconds)
        return 0

    def set_key_max_wait_seconds(self, seconds: int | None) -> None:
        """Set the max wait before auto-failover (0/None = no limit)."""
        self._set_session_setting("max_rate_limit_wait_seconds", seconds)

    def key_failover_policy(self) -> Any:
        """The rate-limit key policy (auto-failover flag + max wait).

        The route intent is the default: an explicit ``auto_failover_keys``
        setting still wins, but otherwise "keys/providers/models" failover
        enables key rotation and the intent's wait budget bounds how long a
        call will wait before rotating.
        """
        from runtime.rate_limiter import KeyFailoverPolicy

        intent = None
        try:
            intent = self.route_intent()
        except Exception:  # pylint: disable=broad-exception-caught
            intent = None

        settings = self._session_settings()
        explicit_auto = (
            bool(settings.auto_failover_keys)
            if settings is not None and settings.auto_failover_keys is not None
            else None
        )
        if explicit_auto is None:
            auto_failover = bool(intent and intent.allows_keys)
        else:
            auto_failover = explicit_auto

        explicit_wait = self.key_max_wait_seconds()
        if explicit_wait:
            max_wait = explicit_wait
        elif intent is not None:
            max_wait = int(intent.wait_seconds or 0)
        else:
            max_wait = 0
        return KeyFailoverPolicy(
            auto_failover=auto_failover,
            max_wait_seconds=max_wait,
        )

    @property
    def reasoning_effort(self) -> ReasoningEffort:
        """Return the resolved reasoning effort (defaults to NONE)."""
        return self._get_session_setting("reasoning_effort") or ReasoningEffort.NONE

    def set_reasoning_effort(self, value: ReasoningEffort) -> None:
        """Override the reasoning effort setting (creates a new version)."""
        self._set_session_setting("reasoning_effort", value)

    def set_scheduler_strategy(self, value: str | None) -> None:
        """Override the scheduler strategy setting (creates a new version)."""
        self._set_session_setting("scheduler_strategy", value)

    def set_tool_call_syntax(self, value: str | None) -> None:
        """Override the tool call syntax setting (creates a new version)."""
        self._set_session_setting("tool_call_syntax", value)

    def set_max_retries(self, value: int | None) -> None:
        """Override the max retries setting (creates a new version)."""
        self._set_session_setting("max_retries", value)

    def set_max_turns(self, value: int | None) -> None:
        """Override the max turns setting (creates a new version)."""
        self._set_session_setting("max_turns", value)

    def set_max_unattended_turns(self, value: int | None) -> None:
        """Override the max unattended turns setting (creates a new version)."""
        self._set_session_setting("max_unattended_turns", value)
    def set_precision(self, value: int | None) -> None:
        """Override the precision setting (creates a new version)."""
        self._set_session_setting("precision", value)


    def set_max_history_messages(self, value: int | None) -> None:
        """Override the max history messages setting (creates a new version)."""
        self._set_session_setting("max_history_messages", value)

    def set_priority(self, value: int | None) -> None:
        """Override the priority setting (creates a new version)."""
        self._set_session_setting("priority", value)

    @property
    def max_retries(self) -> int:
        """Return the resolved max retries."""
        return self._get_session_setting("max_retries")

    @property
    def max_turns(self) -> int:
        """Return the resolved max turns."""
        return self._get_session_setting("max_turns")

    @property
    def current_turn_count(self) -> int:
        """Return the current turn count from the session model."""
        return self.model.turn_count

    def count_turn(self) -> None:
        """Increment the turn counter on the session model."""
        self.model.atomic_update(turn_count=self.model.turn_count + 1)

    def reset_turn_count(self) -> None:
        """Reset the turn counter to zero."""
        self.model.atomic_update(turn_count=0)

    @property
    def max_unattended_turns(self) -> int:
        """Return the resolved max unattended turns."""
        return self._get_session_setting("max_unattended_turns")

    @property
    def precision(self) -> int:
        """Return precision"""
        return self._get_session_setting("precision")

    @property
    def current_unattended_turn_count(self) -> int:
        """Return the current unattended turn count."""
        self.model.refresh_from_db()
        return self.model.unattended_turn_count

    def count_unattended_turn(self) -> None:
        """Increment the unattended turn counter."""
        self.model.atomic_update(unattended_turn_count=self.model.unattended_turn_count + 1)

    def reset_unattended_turn_count(self) -> None:
        """Reset the unattended turn counter to zero."""
        try:
            self.model.atomic_update(unattended_turn_count=0)
        except Exception as e:
            print("Failed to update", e)

    @property
    def max_history_messages(self) -> int:
        """Return the resolved max history messages."""
        return self._get_session_setting("max_history_messages") or 0

    @property
    def auto_compact_max_tokens(self) -> int:
        """Hard token threshold triggering reactive auto-compaction (0 = disabled)."""
        return self._get_session_setting("auto_compact_max_tokens") or 0

    @property
    def auto_compact_min_tokens(self) -> int:
        """Context floor for idle-triggered compaction (0 = idle compaction disabled)."""
        return self._get_session_setting("auto_compact_min_tokens") or 0

    @property
    def auto_compact_idle_seconds(self) -> int:
        """Idle seconds after which an oversized session is compacted (0 = disabled)."""
        return self._get_session_setting("auto_compact_idle_seconds") or 0

    @property
    def auto_compact_keep_percent(self) -> int | None:
        """Percentage of newest tokens kept in full on compaction.

        *None* (unset) means the default (15); an explicit ``0`` keeps
        nothing — the whole range is compacted. No ``or 0`` coercion here:
        ``history_limiter`` must tell unset apart from explicit zero.
        """
        return self._get_session_setting("auto_compact_keep_percent")

    @property
    def priority(self) -> int:
        """Return the resolved scheduling priority."""
        return self._get_session_setting("priority")

    def needs_approval(self) -> bool:
        """Return True if session has hit the unattended turn limit."""
        try:
            if self.max_unattended_turns and self.current_unattended_turn_count >= self.max_unattended_turns:
                return True
        except (TypeError, AttributeError):
            pass
        return False

    @property
    def task_prompt(self) -> str | None:
        """Return the resolved task prompt, resolving GenericContent if needed."""
        tp: GenericContent = self._get_session_setting("task_prompt")
        return tp.get() if tp and isinstance(tp, GenericContent) else tp

    @property
    def system_prompt(self) -> str | None:
        """Return the resolved system prompt, resolving GenericContent if needed."""
        sp: GenericContent = self._get_session_setting("system_prompt")
        return sp.get() if sp and isinstance(sp, GenericContent) else sp

    @property
    def inherit_system_prompt(self) -> bool:
        """Return whether this session's agent inherits parent system prompts."""
        return bool(self._get_session_setting("inherit_system_prompt"))

    @property
    def autoload(self) -> dict | None:
        """Return the resolved AGENTS.md autoload config (or *None*)."""
        value = self._get_session_setting("autoload")
        return dict(value) if isinstance(value, dict) else None

    @property
    def guidance_file_index_limit(self) -> int | None:
        """Return the resolved guidance-file index cap override (or *None*)."""
        return self._get_session_setting("guidance_file_index_limit")

    @property
    def load_guidance_file_index(self) -> bool | None:
        """Return the resolved guidance-file index toggle override (or *None*)."""
        return self._get_session_setting("load_guidance_file_index")

    @property
    def access(self) -> dict | None:
        """Return the resolved filesystem access policy block, if any."""
        return self._get_session_setting("access")

    @property
    def system_prompt_chain(self) -> list[str]:
        """Return all system prompts in inheritance order.

        When inheritSystemPrompt is enabled, returns prompts from parent
        agents first, then the current agent's prompt. Otherwise returns
        just the current agent's prompt.
        """
        return self.agent.system_prompt_chain

    @property
    def session_bootstrap_chain(self) -> list[str]:
        """Return inherited ``sessionBootstrap`` templates, parents first."""
        return self.agent.session_bootstrap_chain

    @property
    def scheduler_strategy(self) -> str | None:
        """Return the resolved scheduler strategy."""
        return self._get_session_setting("scheduler_strategy")

    @property
    def tool_call_syntax(self) -> str | None:
        """Return the resolved tool call syntax."""
        return self._get_session_setting("tool_call_syntax")

    # ------------------------------------------------------------------
    # Commands (resolved from agent, filtered by session overrides)
    # ------------------------------------------------------------------

    @property
    def commandNames(self) -> list[str]:
        """Return the resolved command names."""
        if not hasattr(self, "_cache_command_names"):
            self._cache_command_names = self._get_session_setting("commandNames") or []
        return self._cache_command_names

    @property
    def disallowedCommandNames(self) -> list[str]:
        """Return the resolved disallowed command names."""
        if not hasattr(self, "_cache_disallowed_command_names"):
            self._cache_disallowed_command_names = (
                self._get_session_setting("disallowedCommandNames") or []
            )
        return self._cache_disallowed_command_names

    def _filter_allowed_names(self, tdvs: list[TaskDefinitionVersion], disallowed: list[str]) -> list[str]:
        """Return names from *tdvs* that don't match any disallowed pattern."""
        return [
            tdv.task_definition.name
            for tdv in tdvs
            if not is_name_disallowed(tdv.task_definition.name, tdv.task_definition.group_name, disallowed)
        ]

    @property
    def allowedCommandNames(self) -> list[str]:
        """Return concrete command names, expanded from patterns via the resolved M2M."""
        if not hasattr(self, "_cache_allowed_command_names"):
            self._cache_allowed_command_names = self._filter_allowed_names(
                self.agent.allowedCommands, self.disallowedCommandNames
            )
        return self._cache_allowed_command_names

    @property
    def allowedCommands(self) -> list[TaskDefinitionVersion]:
        """Return allowed command TaskDefinitionVersion instances (from agent)."""
        if not hasattr(self, "_cache_allowed_commands"):
            self._cache_allowed_commands = list(self.agent.allowedCommands)
        return self._cache_allowed_commands

    def get_command(self, name: str) -> BoundTask | None:
        """Return a BoundTask for command *name*, or *None*."""
        if name not in self.allowedCommandNames:
            return None
        tdv = self.agent.get_command(name)
        if tdv:
            return BoundTask(session=self, task_definition_version=tdv)
        return None

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    @property
    def taskNames(self) -> list[str]:
        """Return the resolved task names."""
        if not hasattr(self, "_cache_task_names"):
            self._cache_task_names = self._get_session_setting("taskNames") or []
        return self._cache_task_names

    @property
    def disallowedTaskNames(self) -> list[str]:
        """Return the resolved disallowed task names."""
        if not hasattr(self, "_cache_disallowed_task_names"):
            self._cache_disallowed_task_names = (
                self._get_session_setting("disallowedTaskNames") or []
            )
        return self._cache_disallowed_task_names

    @property
    def allowedTaskNames(self) -> list[str]:
        """Return concrete task names, expanded from patterns via the resolved M2M."""
        if not hasattr(self, "_cache_allowed_task_names"):
            self._cache_allowed_task_names = self._filter_allowed_names(
                self.agent.allowedTasks, self.disallowedTaskNames
            )
        return self._cache_allowed_task_names

    @property
    def allowedTasks(self) -> list[TaskDefinitionVersion]:
        """Return allowed task TaskDefinitionVersion instances (from agent)."""
        if not hasattr(self, "_cache_allowed_tasks"):
            self._cache_allowed_tasks = list(self.agent.allowedTasks)
        return self._cache_allowed_tasks

    def get_task(self, name: str) -> BoundTask | None:
        """Return a BoundTask for task *name*, or *None*."""
        if name not in self.allowedTaskNames:
            return None
        tdv = self.agent.get_task(name)
        if tdv:
            return BoundTask(session=self, task_definition_version=tdv)
        return None

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    @property
    def toolNames(self) -> list[str]:
        """Return the resolved tool names."""
        if not hasattr(self, "_cache_tool_names"):
            self._cache_tool_names = self._get_session_setting("toolNames") or []
        return self._cache_tool_names

    @property
    def disallowedToolNames(self) -> list[str]:
        """Return the resolved disallowed tool names."""
        if not hasattr(self, "_cache_disallowed_tool_names"):
            self._cache_disallowed_tool_names = (
                self._get_session_setting("disallowedToolNames") or []
            )
        return self._cache_disallowed_tool_names

    @property
    def allowedToolNames(self) -> list[str]:
        """Return concrete tool names, expanded from patterns via the resolved M2M."""
        if not hasattr(self, "_cache_allowed_tool_names"):
            self._cache_allowed_tool_names = self._filter_allowed_names(
                self.agent.allowedTools, self.disallowedToolNames
            )
        return self._cache_allowed_tool_names

    @property
    def allowedTools(self) -> list[TaskDefinitionVersion]:
        """Return allowed tool TaskDefinitionVersion instances (from agent)."""
        if not hasattr(self, "_cache_allowed_tools"):
            self._cache_allowed_tools = list(self.agent.allowedTools)
        return self._cache_allowed_tools

    def get_tool(self, name: str) -> BoundTask | None:
        """Return a BoundTask for tool *name*, or *None*."""
        if name not in self.allowedToolNames:
            return None
        tdv = self.agent.get_tool(name)
        if tdv:
            return BoundTask(session=self, task_definition_version=tdv)
        return None

    # ------------------------------------------------------------------
    # Skills
    # ------------------------------------------------------------------

    @property
    def skillNames(self) -> list[str]:
        """Return the resolved skill names."""
        return self._get_session_setting("skillNames") or []

    @property
    def disallowedSkillNames(self) -> list[str]:
        """Return the resolved disallowed skill names."""
        return self._get_session_setting("disallowedSkillNames") or []

    @property
    def allowedSkillNames(self) -> list[str]:
        """Return skill names minus those disallowed."""
        return list(set(self.skillNames) - set(self.disallowedSkillNames))

    def get_skill(self, name: str) -> SkillModelVersion | None:
        """Return the SkillModelVersion for *name*, or *None*."""
        if name in self.allowedSkillNames:
            return self.agent.get_skill(name)
        return None

    # ------------------------------------------------------------------
    # Session state
    # ------------------------------------------------------------------

    @property
    def is_active(self) -> bool:
        """Return whether the session is active."""
        return self.model.is_active

    @property
    def is_paused(self) -> bool:
        """Return whether the session is soft-paused (fresh read).

        Reads straight from the DB so workers with a stale cached model
        still observe a pause set from the UI/API.
        """
        from server.models.sessions.session import SessionModel as _SM

        try:
            return bool(
                _SM.objects.filter(pk=self.model.pk)
                .values_list("is_paused", flat=True)
                .first()
            )
        except Exception:  # pylint: disable=broad-exception-caught
            return bool(getattr(self.model, "is_paused", False))

    def _descendant_sessions(self) -> list[SessionModel]:
        """Return all transitive child sessions (BFS, cycle-safe).

        ``parent_session`` is the FK that links a turn's forks, delegated
        subsessions and work-item executors to the session that created them.
        """
        seen: set[int] = {self.model.pk}
        descendants: list[SessionModel] = []
        frontier = [self.model.pk]
        while frontier:
            children = list(
                SessionModel.objects.filter(parent_session_id__in=frontier)
            )
            new = [child for child in children if child.pk not in seen]
            if not new:
                break
            seen.update(child.pk for child in new)
            descendants.extend(new)
            frontier = [child.pk for child in new]
        return descendants

    def _set_descendants_paused(self, paused: bool) -> list[SessionModel]:
        """Pause/unpause every descendant, publishing a UI event per row.

        Rows already in the requested state are skipped so no spurious
        ``is_paused`` transitions are published.
        """
        descendants = self._descendant_sessions()
        for child in descendants:
            try:
                child.atomic_update(is_paused=paused, expect={"is_paused": not paused})
            except Exception:  # pylint: disable=broad-exception-caught
                try:
                    SessionModel.atomic_update_by_pk(
                        child.pk, is_paused=paused, expect={"is_paused": not paused}
                    )
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
        return descendants

    def pause(self) -> None:
        """Soft-pause this session and all of its subsessions.

        Active ``ACTIVE_RUNNING`` taskruns are never aborted — they run to
        completion.  Every *new* run creation funnels through
        ``CallScheduler.start_new_taskrun``, which refuses to pick up calls
        while paused, so continuations (next ``process_turn`` link,
        cron/data-flow/subagent deliveries, retries, rate-limit releases)
        park in ``WAITING_QUEUE``/``WAITING_RETRY``/``WAITING_RATELIMIT``
        until :meth:`resume`.  No hooks fire; ``is_active`` is untouched.

        Child sessions are paused too: a paused parent must not keep doing
        work through subsessions it already spawned.
        """
        try:
            self.model.atomic_update(is_paused=True)
        except Exception:  # pylint: disable=broad-exception-caught
            from server.models.sessions.session import SessionModel as _SM

            _SM.atomic_update_by_pk(self.model.pk, is_paused=True)
            try:
                self.model.is_paused = True
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        self._set_descendants_paused(True)

    def resume(self) -> None:
        """Clear a soft-pause on this session and its subsessions.

        Unsets the flags first, then releases the head of each session's
        ``WAITING_QUEUE`` (FIFO gate honoured).  Rate-limited/retry/scheduled
        calls are picked up by the regular 10s tick; queue heads are released
        here so the UI feels instant.
        """
        try:
            self.model.atomic_update(is_paused=False)
        except Exception:  # pylint: disable=broad-exception-caught
            from server.models.sessions.session import SessionModel as _SM

            _SM.atomic_update_by_pk(self.model.pk, is_paused=False)
            try:
                self.model.is_paused = False
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        descendants = self._set_descendants_paused(False)
        try:
            from runtime.tasks.call_scheduler import CallScheduler
        except Exception:  # pylint: disable=broad-exception-caught
            return
        for session in [self.model, *descendants]:
            try:
                CallScheduler._release_next_queued_call(session)
            except Exception:  # pylint: disable=broad-exception-caught
                pass

    # ------------------------------------------------------------------
    # Subagents
    # ------------------------------------------------------------------

    @property
    def subagentNames(self) -> list[str]:
        """Return the resolved subagent names."""
        return self._get_session_setting("subagentNames") or []

    @property
    def disallowedSubagentNames(self) -> list[str]:
        """Return the resolved disallowed subagent names."""
        return self._get_session_setting("disallowedSubagentNames") or []

    @property
    def allowedSubagentNames(self) -> list[str]:
        """Return subagent names minus those disallowed."""
        return list(set(self.subagentNames) - set(self.disallowedSubagentNames))

    @property
    def allowedSubagents(self) -> list[AgentVersionModel]:
        """Return allowed subagent AgentVersionModel instances (from agent)."""
        return [s for s in [self.get_subagent(name) for name in self.allowedSubagentNames] if s]

    def get_subagent(self, name: str) -> AgentVersionModel | None:
        """Return the AgentVersionModel for subagent *name*, or *None*."""
        if name in self.allowedSubagentNames:
            return self.agent.get_subagent(name)
        return None

    def subagent_config(self, name: str) -> dict:
        """Return the subagent configuration dict for *name*."""
        return self.agent.subagent_config(name)

    # ------------------------------------------------------------------
    # Child-session creation
    # ------------------------------------------------------------------

    def resolve_agent_version(self, name: str | None = None) -> AgentVersionModel | None:
        """Resolve an agent version by name.

        Prefers an allowed subagent of this session; falls back to a top-level
        agent looked up by name — so framework/internal agents that are
        deliberately excluded from the subagent allowlist (e.g. ``baseagent``,
        ``approval_decider``) can still be spawned by name. Returns ``None``
        when neither exists.
        """
        name = name or self.agent.name
        if (av := self.get_subagent(name)):
            return av
        from server.models.agents.agent import AgentModel

        model = AgentModel.objects.filter(name=name).first()
        if model is None:
            return None
        version = model.latest_agent_version
        if version is not None and getattr(version, "visibility", None) == "mixin":
            # A mixin is a partial bundle, never a session agent — even when
            # a caller opts into framework-internal names.
            return None
        return model.get_runtime().get_version_model()

    def fork(  # pylint: disable=too-many-arguments
        self,
        *,
        name: str,
        description: str = "",
        display_name: str | None = None,
        session_type: str = "",
        group_key: str = "",
        workspace: Any = None,
        preserve_history: bool = False,
        anchor: Message | None = None,
        settings: SettingsModel | None = None,
        **settings_overrides: Any,
    ) -> "Session":
        """Create a child session running the *same* agent as this one.

        The child inherits this session's settings (with trailing keyword
        arguments applied on top as field overrides — e.g. ``access={...}`` —
        not a nested ``settings_overrides=`` dict). Use
        :meth:`spawn_subagent` to run a *different* agent's session.

        ``group_key`` is a non-unique grouping key (``domain:task``) stored on
        the child session; unlike settings it is never inherited implicitly.

        ``preserve_history`` (or an explicit ``anchor`` message) grafts the
        child's message chain onto this session's, so the child sees the
        conversation up to that point.
        """
        _reject_nested_settings_overrides(settings_overrides)
        agent_version = self.agent.get_version_model()
        child_sv = agent_version.get_or_create_session(
            name=name,
            description=description,
            display_name=display_name,
            workspace=workspace if workspace is not None else self.workspace,
            parent_session_version=self.get_version_model(),
            session_type=session_type,
            group_key=group_key,
            settings_inherit=True,
            settings=settings,
            settings_overrides=settings_overrides or None,
        )
        child = Session(session_model=child_sv.session, pinned_session_version=child_sv)
        if anchor is None and preserve_history:
            anchor = self.get_last_message()
        if anchor is not None:
            child.link_history_to(self, anchor=anchor)
        return child

    def spawn_subagent(  # pylint: disable=too-many-arguments
        self,
        agent: str | AgentVersionModel,
        *,
        name: str,
        description: str = "",
        display_name: str | None = None,
        session_type: str = "",
        group_key: str = "",
        workspace: Any = None,
        project: Any = None,
        settings: SettingsModel | None = None,
        allow_internal: bool = False,
        anchor: Message | None = None,
        preserve_history: bool = False,
        **settings_overrides: Any,
    ) -> "Session | None":
        """Create a child session for another agent (possibly a different one).

        *agent* may be an agent **name** or an already-resolved
        ``AgentVersionModel``. A name is resolved through this session's
        subagent allowlist (:meth:`get_subagent`); pass ``allow_internal=True``
        to additionally resolve framework/internal agents (e.g. ``baseagent``,
        ``approval_decider``) that are deliberately excluded from the allowlist
        (:meth:`resolve_agent_version`). Returns ``None`` when a name cannot be
        resolved — callers decide how to report that.

        Unlike :meth:`fork`, the child inherits **none** of this session's
        settings — the parent's agent-config overrides must never
        shadow the child agent's own settings. Pass ``settings`` for an exact
        row, or settings **fields** as trailing keyword arguments (for example
        ``access={...}``) for anything the child explicitly needs. There is no
        ``settings_overrides=`` keyword — trailing kwargs already are the
        overrides.
        ``preserve_history`` (or an explicit ``anchor`` message) grafts the
        child's message chain onto this session's, mirroring :meth:`fork`.

        ``project`` (a ``Project`` row, optional) binds the child session to
        that project scope (``SessionModel.parent_project``) so project-scoped
        tools — e.g. ``admin_tool`` or the collection helpers — resolve
        the right scope. The runtime collection classes pass this
        automatically (e.g. via ``get_assistant_session()``).

        ``group_key`` is a non-unique grouping key (``domain:task``) stored on
        the child session, so callers can later group same-agent sessions.
        """
        _reject_nested_settings_overrides(settings_overrides)
        if isinstance(agent, str):
            agent_version = (
                self.resolve_agent_version(agent) if allow_internal
                else self.get_subagent(agent)
            )
        else:
            agent_version = agent
        if agent_version is None:
            return None
        child_sv = agent_version.get_or_create_session(
            name=name,
            description=description,
            display_name=display_name,
            workspace=workspace if workspace is not None else self.workspace,
            parent_session_version=self.get_version_model(),
            session_type=session_type,
            group_key=group_key,
            settings_inherit=False,
            settings=settings,
            settings_overrides=settings_overrides or None,
        )
        child = Session(session_model=child_sv.session, pinned_session_version=child_sv)
        if project is not None:
            try:
                project_pk = project.pk
            except AttributeError:
                project_pk = None
            if project_pk is not None and child.model.parent_project_id != project_pk:
                child.model.parent_project = project
                child.model.save(update_fields=["parent_project_id"])
        if anchor is None and preserve_history:
            anchor = self.get_last_message()
        if anchor is not None:
            child.link_history_to(self, anchor=anchor)
        return child

    def link_history_to(self, parent: "Session", anchor: Message | None = None) -> Message:
        """Create a hidden anchor message so this session's chain continues
        from *parent*'s conversation at *anchor* (defaults to its last message).

        A session gets exactly one history anchor.  Repeated calls (for example
        several subtask tool calls landing on a reused child session) return the
        existing anchor instead of splicing more copies into the chain; messages
        added afterwards keep chaining off that one anchor.
        """
        from server.models.enums.message_enums import (
            MessagePartType,
            MessageRole,
            MessageType,
        )

        if anchor is None:
            anchor = parent.get_last_message()

        # Concurrent forks can reuse the same child session, so serialise the
        # check and the write on that session row.
        with transaction.atomic():
            SessionModel.objects.select_for_update().get(pk=self.model.pk)
            existing = (
                Message.objects.filter(
                    session=self.model,
                    role=MessageRole.INFO,
                    message_type=MessageType.INFO,
                    parts__type=MessagePartType.MESSAGE,
                    parts__content__content__startswith=FORK_ANCHOR_PREFIX,
                )
                .order_by("pk")
                .first()
            )
            if existing is not None:
                return existing
            return self._persist_message(
                role=MessageRole.INFO,
                message_type=MessageType.INFO,
                content=f"{FORK_ANCHOR_PREFIX}{parent.model.pk}.",
                hide_from_context=True,
                prev_message=anchor,
            )

    # ------------------------------------------------------------------
    # Setting resolution  (agent → session override chain)
    # ------------------------------------------------------------------

    def _get_session_setting(self, name: str) -> Any:
        """
        Resolve a setting by checking the session's override first, then
        falling back to the agent version's configured value.

        List-typed settings support a wildcard ``"+"`` that marks the
        insertion point where the agent-level list is spliced in.
        """
        session_settings = self._session_settings()
        if not session_settings:  # we overwrite nothing, use agents profile
            return self.agent.get_agent_setting(name)

        # we might overwrite agent profile values
        session_settings_value = getattr(session_settings, name)
        if session_settings_value is None:  # we dont..
            return self.agent.get_agent_setting(name)

        if isinstance(session_settings_value, (str, int, bool, float, GenericContent)):
            return session_settings_value

        if isinstance(session_settings_value, (list,)):
            if "+" not in session_settings_value:  # overwrite parent list
                return list(session_settings_value)
            idx = session_settings_value.index("+")
            agent_value = self.agent.get_agent_setting(name)
            return [
                *session_settings_value[:idx],
                *(agent_value if isinstance(agent_value, list) else ([agent_value] if agent_value is not None else [])),
                *session_settings_value[idx + 1:],
            ]
        elif isinstance(session_settings_value, dict):
            return session_settings_value
        elif isinstance(session_settings_value, AiModel): 
            return session_settings_value
        else:
            raise Exception(
                f"_get_session_setting does not yet support type of '{name}': "
                f"{type(session_settings_value)}"
            )
        return session_settings_value

    def _set_session_setting(self, name: str, value: Any) -> None:
        """
        Persist a setting override.  Creates a new SettingsModel row and a new
        SessionVersion row (copy-on-write).
        """
        from django.db import transaction

        with transaction.atomic():
            session_model = type(self.model).objects.select_for_update().select_related(
                "latest_session_version__session_settings"
            ).get(pk=self.model.pk)
            session_version_model = session_model.latest_session_version
            if session_version_model is None:
                session_version_model = self.get_version_model()

            source_settings = session_version_model.session_settings
            if source_settings is not None and getattr(source_settings, name) == value:
                return

            settings_fields = {
                field.attname: getattr(source_settings, field.attname)
                for field in SettingsModel._meta.concrete_fields
                if source_settings is not None
                and not field.primary_key
                and field.name not in ("created_at", "updated_at")
            }
            new_session_setting = SettingsModel(**settings_fields)
            setattr(new_session_setting, name, value)
            new_session_setting.full_clean(exclude=["commit"])
            new_session_setting.save()

            version_fields = {
                field.attname: getattr(session_version_model, field.attname)
                for field in session_version_model._meta.concrete_fields
                if not field.primary_key and field.name not in ("created_at", "updated_at")
            }
            version_fields["version_number"] = session_version_model.version_number + 1
            version_fields["session_settings_id"] = new_session_setting.pk
            new_session_version = type(session_version_model)(**version_fields)
            new_session_version.save()

            setattr(session_model, "latest_session_version", new_session_version)
            session_model.save(update_fields=["latest_session_version"])
            setattr(self.model, "latest_session_version", new_session_version)
            self._pinned_session_version = new_session_version

    def _set_session_property(self, name: str, value: Any) -> None:
        """
        Persist a property override on the session version.
        Creates a new SessionVersion row (copy-on-write).
        """
        with transaction.atomic():
            session_model = type(self.model).objects.select_for_update().get(pk=self.model.pk)
            session_version_model = session_model.latest_session_version or self.get_version_model()
            if getattr(session_version_model, name) == value:
                return

            version_fields = {
                field.attname: getattr(session_version_model, field.attname)
                for field in session_version_model._meta.concrete_fields
                if not field.primary_key and field.name not in ("created_at", "updated_at")
            }
            field = session_version_model._meta.get_field(name)
            version_fields[field.attname] = getattr(value, "pk", value) if field.is_relation else value
            version_fields["version_number"] = session_version_model.version_number + 1
            new_session_version = type(session_version_model)(**version_fields)
            new_session_version.save()
            setattr(session_model, "latest_session_version", new_session_version)
            session_model.save(update_fields=["latest_session_version"])
            setattr(self.model, "latest_session_version", new_session_version)
            self._pinned_session_version = new_session_version

    def get_version_model(self) -> SessionVersionModel:
        """Return the pinned session version, or the session's latest version.

        Raises ``RuntimeError`` when the session has no version at all
        (``latest_session_version_id IS NULL``).  That state is inconsistent —
        every setting resolves through a version — and shows up on legacy rows
        created without pointing the session at its version.  Sweeping code
        (e.g. the idle-compaction scan) should skip such sessions instead of
        calling in here.
        """
        if self._pinned_session_version:
            return self._pinned_session_version
        version_id = self.model.latest_session_version_id
        if version_id is None:
            raise RuntimeError(
                f"session {self.model.pk} has no session version "
                "(latest_session_version is NULL)"
            )
        # Immutable rows: serve from the per-process cache by pk instead of
        # traversing the FK (one query per wrapper per turn otherwise).
        # A dangling id raises SessionVersionModel.DoesNotExist, matching
        # the old FK-traversal behaviour.
        return SessionVersionModel.objects.cached_get(version_id)

    def _session_settings(self) -> SettingsModel | None:
        """This session's settings snapshot, from the immutable cache."""
        settings_id = self.get_version_model().session_settings_id
        if settings_id is None:
            return None
        try:
            return SettingsModel.objects.cached_get(settings_id)
        except SettingsModel.DoesNotExist:
            return None

    def is_newest_version(self):
        if self._pinned_session_version:
            return self._pinned_session_version == self.model.latest_session_version
        return True
     

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    def _persist_message(  # pylint: disable=too-many-arguments
        self,
        *,
        role: str = "user",
        message_type: str | None = None,
        parts: List[Dict] | None = None,
        content: str | None = None,
        response: Response | None = None,
        hide_from_context: bool = False,
        pin_to_context: bool = False,
        prev_message: Message | None = None,
    ) -> Message:
        """Low-level, synchronous message creation for framework internals.

        Used only for messages that must exist *before* the caller continues
        (the hidden fork anchor in :meth:`link_history_to` and the compaction
        marker).  Everything user-facing goes through
        :meth:`add_user_message` so the scheduler and task pipeline apply.
        """
        from server.models.enums.message_enums import MessageContentType, MessagePartType

        resolved_parts: List[Dict] = []
        if content is not None:
            resolved_parts.append(
                {
                    "type": MessagePartType.MESSAGE,
                    "content_type": MessageContentType.TEXT,
                    "content": content,
                }
            )
        if parts:
            resolved_parts.extend(parts)
        if not resolved_parts:
            raise ValueError("_persist_message requires 'content' or 'parts'")

        session_version = self.get_version_model()
        if prev_message is None:
            prev_message = self.get_last_message()

        message = Message.objects.create(
            role=role,
            message_type=message_type or default_type_for_role(role),
            session=session_version.session,
            session_version=session_version,
            response=response,
            prev_message=prev_message,
            hide_from_context=hide_from_context,
            pin_to_context=pin_to_context,
        )
        for part in resolved_parts:
            message.add_part(
                type=part["type"],
                content_type=part["content_type"],
                content=part["content"],
                template_data=part.get("template_data", None),
                tool_call=part.get("tool_call", None),
                native=part.get("native", None),
            )

        # Two-phase write (see Message.save): publish only now parts exist.
        message.publish("create")
        return message

    def add_user_message(self, message: Any = None, force: bool = False, execute_turn: bool = True) -> Any:
        """
        Ingest a user message into this session.

        *message* accepts the flexible spec documented in
        :func:`runtime.session.messages.normalize_messages`: a bare string, a
        list of strings / part dicts (one message, many parts) or a list of
        message dicts (mixed roles).  A single user message whose first part
        starts with ``/`` is routed as a slash command.

        The session scheduler strategy (queue / interrupt / merge) is honoured
        unless *force* is True.  When *execute_turn* is False the message(s)
        are only persisted and no ``process_turn`` is started.

        Parameters
        ----------
        message : Any
            The message spec (string, part dict(s) or message dict(s)).
        force : bool
            If True, bypass the scheduler strategy and dispatch immediately.
        execute_turn : bool
            Whether to start a ``process_turn`` for the message(s).
        """
        messages = self._prepare_inbound(message)

        self.set_is_active(True)

        bound_task, call_kwargs, is_command = self._resolve_inbound_task(messages, execute_turn)

        if not force:
            strategy = self.scheduler_strategy
            # Pure persists (compaction INFO notices, hook anchors) start no
            # turn and fire no query, so there is nothing to serialize — they
            # must land immediately even while tool work is live.  Without
            # this carve-out the widened liveness check below would park
            # them and they would surface late and out of chain order.
            persist_only = (execute_turn is False) and not is_command
            if not persist_only and strategy in ("queue", "batch"):
                if self._has_active_call():
                    # TODO(batch): coalesce parked messages into a single turn
                    # (persist all, run one turn on the last) instead of FIFO.
                    return self._park_call(bound_task, call_kwargs)
                return bound_task.delay(**call_kwargs)
            if not persist_only and strategy == "interrupt":
                if self._has_active_call():
                    self.stop_generation()
                return bound_task.delay(**call_kwargs)
            if not persist_only and strategy == "merge":
                if self._has_active_call():
                    return self.steer_message(message, execute_turn=execute_turn)

        return bound_task.delay(**call_kwargs)

    def _prepare_inbound(self, message: Any) -> List[Dict]:
        """Normalize *message* and guard image parts against a non-vision model."""
        messages = normalize_messages(message)
        parts = [part for msg in messages for part in msg["parts"]]
        self._guard_image_parts_against_non_vision_model(parts)
        return messages

    def _resolve_inbound_task(self, messages: List[Dict], execute_turn: bool = True) -> tuple:
        """Resolve normalized *messages* into ``(bound_task, call_kwargs, is_command)``.

        Exactly one user message whose first part starts with ``/`` routes to
        ``ingest_slash_command``; everything else routes to
        ``ingest_user_message`` with *execute_turn* threaded through.
        """
        is_command = False
        cmd = ""
        parsed_kwargs: dict = {}

        first = messages[0]
        first_parts = first["parts"]
        is_slash = (
            len(messages) == 1
            and first["role"] == "user"
            and bool(first_parts)
            and isinstance(first_parts[0]["content"], str)
            and first_parts[0]["content"].startswith("/")
        )

        if is_slash:
            full_cmd_str = "".join(
                part["content"] for part in first_parts if isinstance(part["content"], str)
            ).strip()
            cmd = full_cmd_str.split(None, 1)[0][1:].strip()
            bound_cmd = self.get_command(cmd)
            if not bound_cmd:
                bound_cmd = self.get_tool(cmd)
            if bound_cmd:
                is_command = True
                cmd_payload = full_cmd_str[1 + len(cmd):].strip()
                try:
                    parsed_kwargs = json.loads(cmd_payload)
                except (json.JSONDecodeError, TypeError):
                    try:
                        _payload_ast_tree = ast.parse(f"f({cmd_payload})")
                        call = _payload_ast_tree.body[0].value if _payload_ast_tree.body else None
                        parsed_kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords} if call else {}
                    except SyntaxError:
                        raise ValueError(
                            f"Could not parse arguments for /{cmd}. "
                            f"Expected JSON or Python keyword arguments, got: {cmd_payload!r}"
                        )

        if is_command:
            bound_task = self.get_task("ingest_slash_command")
            call_kwargs: dict = dict(command_name=cmd, **parsed_kwargs)
        else:
            bound_task = self.get_task("ingest_user_message")
            call_kwargs = dict(message=messages, execute_turn=execute_turn)
        return bound_task, call_kwargs, is_command

    def _park_call(self, bound_task, call_kwargs):
        """Create the call parked at ``WAITING_QUEUE``.

        The parked call waits while a live turn runs and is released FIFO
        when the turn ends (drain in ``_on_taskcall_ended`` + tick fallback).
        """
        with transaction.atomic():
            SessionModel.objects.select_for_update().get(pk=self.model.pk)
            ti = bound_task.instance(kwargs=call_kwargs)
            taskcall = ti.create_call(kwargs=call_kwargs)
            from server.models.tasks.agent_task_call import AgentTaskCall as _ATC
            from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
            taskcall.atomic_update(
                status=TaskCallStatus.WAITING,
                status_detail=TaskCallStatusDetail.WAITING_QUEUE,
            )
            return taskcall

    def queue_message(self, message: Any = None) -> Any:
        """Park *message* to run after the live turn finishes ("Queue message").

        Parks whenever a turn is active, regardless of scheduler strategy;
        dispatches immediately when idle.
        """
        messages = self._prepare_inbound(message)

        self.set_is_active(True)

        bound_task, call_kwargs, _ = self._resolve_inbound_task(messages, execute_turn=True)
        if self._has_active_call():
            return self._park_call(bound_task, call_kwargs)
        return bound_task.delay(**call_kwargs)

    def steer_message(self, message: Any = None, execute_turn: bool = True) -> Any:
        """Insert *message* into the running turn ("Steer current response").

        Persists the user message immediately so the next ``process_turn``
        of the live chain picks it up via history.  Slash commands bypass
        steering and dispatch immediately (their chain builds no LLM query).
        When the turn ended in the meantime, a fresh ``process_turn`` is
        dispatched for the message instead of leaving it unprocessed.
        """
        messages = self._prepare_inbound(message)

        self.set_is_active(True)

        bound_task, call_kwargs, is_command = self._resolve_inbound_task(messages, execute_turn=execute_turn)
        if is_command:
            return bound_task.delay(**call_kwargs)

        process_turn = self.get_task("process_turn")
        if process_turn is None:
            return bound_task.delay(**call_kwargs)

        from server.models.message import Message as _Msg

        session_version = self.get_version_model()
        prev_message = self.get_last_message()
        created = None
        for spec in messages:
            created = _Msg.objects.create(
                role=spec["role"],
                message_type=spec.get("message_type") or default_type_for_role(spec["role"]),
                session=session_version.session,
                session_version=session_version,
                prev_message=prev_message,
            )
            for part in spec["parts"]:
                created.add_part(
                    type=part["part_type"],
                    content_type=part["content_type"],
                    content=part["content"],
                    template_data=part.get("template_data", None),
                    tool_call=part.get("tool_call", None),
                    native=part.get("native", None),
                )
            # Two-phase write (see Message.save): publish only now parts exist.
            created.publish("create")
            prev_message = created

        if execute_turn and not self._has_active_call():
            # Turn ended between the check and the insert — start a fresh
            # turn for the message instead of leaving it unprocessed.
            return self._dispatch_steer_continuation(process_turn, created)
        return created

    def _dispatch_steer_continuation(self, process_turn, message) -> Any:
        """Dispatch exactly one continuation turn for a steered message.

        The idle check above can lose a race with a concurrently starting
        turn (e.g. the tick releasing a parked message in the same moment).
        Two live turns would collide on the session's single ``Query`` —
        so when a sibling turn call exists right after our dispatch and
        ours hasn't started yet, ours is re-parked at ``WAITING_QUEUE``
        instead of running in parallel: the tick/session drain releases it
        FIFO once the sibling ends. Sequential, nothing lost (our trigger
        message is intact), never parallel.

        A sibling on the same task instance usually never gets this far:
        ``start_new_taskrun`` already holds the second call at
        ``WAITING_QUEUE`` (``limit_per_instance_parallel_runs=1``) — the
        re-park below then just re-asserts that state.
        """
        from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC

        new_call = process_turn.delay(message=message)
        # Any other live session work (turn, tool call, subagent wait) —
        # not just sibling ingest calls — means a turn is really running.
        sibling_live = (
            _ATC.objects.filter(
                session=self.model,
            )
            .exclude(status=TaskCallStatus.ENDED)
            .exclude(pk=new_call.pk)
            .exclude(status_detail=TaskCallStatusDetail.WAITING_QUEUE)
            .exists()
        )
        if not sibling_live:
            return new_call
        # Sibling turn is really running (not just parked) — park ours
        # behind it. Only valid while ours hasn't started; an already
        # running call is left alone (never observed in practice — a
        # worker cannot pick the run up within this window).
        new_call.atomic_update(
            expect={
                "status_detail__in": [
                    TaskCallStatusDetail.NEW,
                    TaskCallStatusDetail.WAITING_DEPENDENCY,
                    TaskCallStatusDetail.WAITING_QUEUE,
                ],
            },
            status=TaskCallStatus.WAITING,
            status_detail=TaskCallStatusDetail.WAITING_QUEUE,
        )
        return new_call

    def is_busy(self) -> bool:
        """Return True while a turn is running or pending for this session."""
        return self._has_active_call()

    def stop_generation(self) -> int:
        """Cancel the currently running/pending work, if any ("Stop generation").

        Cancels all non-ended root trees in the session — ingest +
        ``process_turn`` chains (so in-flight LLM streaming cannot continue
        the turn) as well as live tool/subagent work from previous turns (a
        still-running tool call would otherwise keep working under the new
        turn).  Fails open queries so query cards refresh.  Parked queue
        entries are pending turn calls too, so they are cancelled as well
        (full stop — use the queue card to drop individual messages).  Safe
        no-op when idle.  Returns the number of active calls stopped.
        """
        from server.models.enums.task_enums import TaskCallStatus
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.tasks.call_scheduler import CallScheduler

        active = list(
            AgentTaskCall.objects.filter(
                session=self.model,
            ).exclude(status=TaskCallStatus.ENDED).values_list("pk", "session_root_task_id")
        )
        roots = {root_id or pk for pk, root_id in active}
        for root_id in roots:
            CallScheduler.cancel_root_tasktree(root_id)

        from server.models.queries.query import Query, QueryStatus

        from runtime.query_failures import record_query_failure

        for query in Query.objects.filter(
            session=self.model,
            status__in=[QueryStatus.WAITING, QueryStatus.ACTIVE],
        ):
            record_query_failure(query, "cancelled", "Generation stopped by user")
        return len(active)

    def _guard_image_parts_against_non_vision_model(self, parts: list[Dict]) -> None:
        """Block image parts when the selected model cannot see images.

        Providers bill image input against vision models only; sending an
        ``image_url`` block to a text-only model either errors or silently
        drops the image.  Raise a clear error naming a few vision-capable
        models so the user can switch instead of losing the image silently.
        """
        if not any(part.get("content_type", "").upper() == "IMAGE" for part in parts):
            return

        aimodel = self.aimodel
        if aimodel is not None and aimodel.vision:
            return

        model_label = "None"
        if aimodel is not None:
            model_label = f"{aimodel.name} ({aimodel.provider_model_id})"

        vision_models = list(
            AiModel.objects.filter(enabled=True, model__vision=True)
            .exclude(api_provider__enabled=False)
            .values_list("name", flat=True)
            .order_by("name")[:6]
        )
        suggestions = ", ".join(vision_models) if vision_models else "(no vision models enabled)"
        raise TypeError(
            f"Cannot attach images: the selected model {model_label} is not vision-capable. "
            f"Switch to a vision-capable model in the composer (e.g. {suggestions}) to send images."
        )

    def request_end(self, reason: str = "deactivated") -> None:
        """End this session via the ``session_end`` task.

        The single deactivation path: ``set_is_active(False)`` is no longer
        called directly, so the ``session_end`` task is the anchor for
        ``after:`` intercept hooks (``docs/session-hooks.md``). Falls back to
        a direct write only if the task is not registered for this agent, so
        a missing script can never leave a session active.
        """
        task = self.get_task("session_end")
        if task is None:
            self.set_is_active(False)
            return
        task.delay(reason=reason)

    def set_is_active(self, new_value: bool) -> None:
        """Mark the session active and stamp the last-activity timestamp.

        Any incoming message (user or subagent) reactivates an inactive
        session and refreshes ``last_active_at``, which the sidebar and
        ``list_subsessions`` use to decide which inactive sessions to show.

        Low-level setter only — it fires no hooks. Deactivation goes through
        :meth:`request_end` (the ``session_end`` task), which is where
        ``session_end`` hooks attach. Pausing is not deactivation; activation
        fires nothing.
        """
        from django.utils import timezone
        now = timezone.now()
        if new_value == self.model.is_active:
            if new_value:
                # Idempotent activation still signals activity: every inbound
                # message path calls this, so the stamp tracks real use.
                self.model.atomic_update(last_active_at=now)
            return

        # Mutual exclusivity: reactivating a session also clears is_archived.
        fields: dict[str, Any] = {"is_active": new_value, "last_active_at": now}
        if new_value and getattr(self.model, "is_archived", False):
            fields["is_archived"] = False
        self.model.atomic_update(**fields)

    def _has_active_call(self) -> bool:
        """Return True if the session has blocking, non-ended work.

        Queue/merge admission ("one live turn per session") must account for
        tool and subagent work too, not just ingest/turn calls: a previous
        turn's tool calls (e.g. a still-running ``update_timeline``) keep the
        session busy after their ``process_turn`` already ended, and a new
        message dispatched on top would fire a second LLM query mid-tool-call.
        Parked ``WAITING_QUEUE`` entries count as pending work as well, so a
        new message cannot jump ahead of an older parked one (FIFO).

        Background waiters are excluded: a call that only waits on argument
        dependencies in another session (subagent result ingestion, workflow
        completion notice) is an async delivery hook, not a live turn.  The
        chat must stay usable while that workflow/subagent keeps running.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.enums.task_enums import TaskCallStatus
        from runtime.tasks.call_scheduler import CallScheduler
        calls = AgentTaskCall.objects.filter(
            session=self.model,
        ).exclude(status=TaskCallStatus.ENDED)
        return CallScheduler.exclude_background_waiters(calls).exists()

    def get_messages(self) -> Any:
        """Return all messages for this session."""
        return Message.objects.filter(session_version__session=self.model)

    def get_last_message(self) -> Message | None:
        """Return the newest message of this session's own chain.

        A message is a tail when it has no ``next_messages`` *in this
        session*.  Forks and subtasks anchor their first message to a parent
        message via ``prev_message`` (cross-session), so a plain
        ``filter(next_messages=None)`` would see those children and hide the
        parent's real tail.
        """
        return (
            self.get_messages()
            .exclude(next_messages__session=self.model)
            .last()
        )

    def _success_token_totals(self, successful: Any, latest_id: int) -> Dict[str, int]:
        """Lifetime SUCCESS token sums for this session, cached.

        Keyed by ``(session_pk, session_created_at, latest_id)``: SUCCESS
        rows have their token fields set once at completion and are never
        mutated afterwards, so the sums can only change when a new SUCCESS
        response lands — which raises ``latest_id`` and misses the cache.
        ``created_at`` distinguishes a session row incarnation if a pk is
        ever reused (DB reset, test rollback).  ``used_context_tokens``
        (the latest prompt count) is *not* cached here; the caller reads
        it fresh each time.  Fail-open: any cache error computes directly.
        """
        result_keys = ("tokens_send", "tokens_received", "tokens_cached", "tokens_reasoning")
        cache_key = None
        session_pk = getattr(self.model, "pk", None)
        if session_pk is not None:
            created_at = getattr(self.model, "created_at", None)
            created_stamp = created_at.isoformat() if hasattr(created_at, "isoformat") else ""
            cache_key = f"agentone:context-usage:{session_pk}:{created_stamp}:{latest_id}"
            try:
                cached = cache.get(cache_key)
                if isinstance(cached, dict) and all(k in cached for k in result_keys):
                    return {k: int(cached[k] or 0) for k in result_keys}
            except Exception:  # pylint: disable=broad-exception-caught
                cache_key = None

        # Single DB-side aggregation instead of fetching every row and
        # summing in Python: one query, constant memory, no N+1.
        totals = successful.aggregate(
            tokens_send=Sum("prompt_tokens"),
            tokens_received=Sum("completion_tokens"),
            tokens_cached=Sum("cached_tokens"),
            tokens_reasoning=Sum("reasoning_tokens"),
        )
        result = {k: int(totals[k] or 0) for k in result_keys}

        if cache_key is not None:
            try:
                cache.set(cache_key, result, timeout=_CONTEXT_USAGE_CACHE_TTL_SECONDS)
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        return result

    def context_usage(self) -> Dict[str, Any]:
        """Return the session's current context-window usage.

        The lifetime token totals are summed over all ``SUCCESS``
        responses (cached per latest response — see
        :meth:`_success_token_totals`); ``used_context_tokens`` is the
        latest SUCCESS response's ``prompt_tokens`` (``Query.tokens`` is
        recalibrated to that backend-reported value on ``Response.save()``,
        so it is accurate, not an estimate).  Returns all-zero usage when
        the session has no SUCCESS response yet.

        Returns a dict with the lifetime ``tokens_send`` / ``tokens_received``
        / ``tokens_cached`` / ``tokens_reasoning`` sums (plus derived cache
        and reasoning rates), ``used_context_tokens`` and
        ``max_context_tokens`` (model window, 0 when unknown), and
        ``used_context_percent`` (0-100+, >100 means over window).
        """
        empty: Dict[str, Any] = {
            "tokens_send": 0,
            "tokens_received": 0,
            "tokens_cached": 0,
            "cache_hit_rate": 0,
            "tokens_reasoning": 0,
            "tokens_reasoning_percent": 0,
            "max_context_tokens": 0,
            "used_context_tokens": 0,
            "used_context_percent": 0,
        }
        try:
            successful = Response.objects.filter(session=self.model, status=ResponseStatus.SUCCESS)
            # Latest SUCCESS row's id (cache marker) and prompt count,
            # without loading the row's content/reasoning/tool_calls.
            latest = successful.order_by("-id").values_list("id", "prompt_tokens").first()
            if latest is None:
                return empty
            latest_id, latest_prompt_tokens = latest

            totals = self._success_token_totals(successful, latest_id)
            tokens_send = totals["tokens_send"]
            tokens_received = totals["tokens_received"]
            tokens_cached = totals["tokens_cached"]
            tokens_reasoning = totals["tokens_reasoning"]

            aimodel = self.aimodel
            max_context_tokens = int(getattr(aimodel, "context_length", 0) or 0) if aimodel else 0
            if not max_context_tokens:
                max_context_tokens = self.auto_compact_max_tokens
            elif (self.auto_compact_max_tokens or 0) > 0:
                max_context_tokens = min(max_context_tokens, self.auto_compact_max_tokens)

            return {
                "tokens_send": tokens_send,
                "tokens_received": tokens_received,
                "tokens_cached": tokens_cached,
                "cache_hit_rate": (100 / tokens_send * tokens_cached) if tokens_send > 0 else 0,
                "tokens_reasoning": tokens_reasoning,
                "tokens_reasoning_percent": (100 / tokens_received * tokens_reasoning) if tokens_received > 0 else 0,
                "max_context_tokens": max_context_tokens,
                "used_context_tokens": latest_prompt_tokens,
                "used_context_percent": (latest_prompt_tokens / max_context_tokens * 100.0) if max_context_tokens > 0 else 0.0,
            }
        except Exception:  # pylint: disable=broad-exception-caught
            return empty
