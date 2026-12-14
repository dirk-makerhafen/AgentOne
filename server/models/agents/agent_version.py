"""Agent version model — snapshot of an agent's configuration at a point in time."""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from cachetools import LRUCache
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import QuerySet
from sortedm2m.fields import SortedManyToManyField

from runtime.agents.agent import Agent
from server.models.base_model import BaseModel
from server.models.content import GenericContent
from server.models.enums.task_enums import TaskType
from server.models.settings import SettingsModel
from server.models.skills.skill_version import SkillModelVersion
from server.models.tasks.task_definition_version import TaskDefinitionVersion
from server.models.immutable_cache import (
    ImmutableManager,
    ImmutableModelMixin,
    cache_immutable_instance,
)
from server.models.workspace import WorkspaceModel
from runtime.observable_keys import id_values, relation_key, row_key

if TYPE_CHECKING:
    from server.models.sessions.session_version import SessionVersionModel


class AgentVisibility(models.TextChoices):
    """Who an agent version is meant for.

    - ``USER``: appears in user pickers (new chat, composer, cron) and is
      spawnable as a subagent. The default.
    - ``SUBAGENT``: hidden from user pickers, but other agents may spawn it
      (planner, researcher, …).
    - ``INTERNAL``: hidden from user pickers *and* from subagent spawning;
      only framework code may instantiate it by name (approval_decider, …).
    - ``MIXIN``: a partial bundle whose params/tasks/tools are inherited by
      extending agents; its visibility never propagates (a mixin is not a
      real agent identity). Hidden from pickers and never spawnable.
    """

    USER = "user", "user"
    SUBAGENT = "subagent", "subagent"
    INTERNAL = "internal", "internal"
    MIXIN = "mixin", "mixin"


DEFAULT_AGENT_VISIBILITY = AgentVisibility.USER.value



class AgentVersionModel(ImmutableModelMixin, BaseModel):
    """A versioned snapshot of an agent's configuration."""

    objects = ImmutableManager()


    agent = models.ForeignKey("server.AgentModel",on_delete=models.CASCADE,related_name="related_agent_versions")

    description = models.TextField(max_length=65500, default="")

    # Undeclared (NULL) means "inherit through extends, else user".
    # Stored per version so changing it bumps the agent version.
    visibility = models.CharField(max_length=16, choices=AgentVisibility.choices, default=None, null=True)

    extends_agent_names = models.JSONField(default=list, blank=True)
    extends_agent_versions = SortedManyToManyField("self", related_name="related_inheritors", default=None, symmetrical=False)

    defined_skill_versions = models.ManyToManyField(SkillModelVersion, default=None, related_name="related_agent_versions", symmetrical=False)
    defined_task_versions = models.ManyToManyField(TaskDefinitionVersion,default=None,related_name="related_agent_versions",symmetrical=False)
    defined_subagent_versions = models.ManyToManyField("self", related_name="related_parents", default=None, symmetrical=False)

    skill_versions = models.ManyToManyField(SkillModelVersion,default=None,related_name="used_by_agent_versions",symmetrical=False,blank=True)
    task_versions = models.ManyToManyField(TaskDefinitionVersion,default=None,related_name="used_by_agent_versions",symmetrical=False,blank=True)
    subagent_versions = models.ManyToManyField("self",default=None,related_name="used_by_agent_versions",symmetrical=False,blank=True)
    subagent_configs = models.JSONField(default=dict, blank=True)

    #: Session-hook entries from ``agent.md`` (``hooks:`` list of dicts:
    #: on/matcher/agent/task/ingest/max_tokens/timeout_seconds — see
    #: ``docs/session-hooks.md`` §7). Own entries only; the extends-chain
    #: merge happens at runtime (``Agent.hooks``). Same pattern as
    #: ``subagent_configs``: set on create, not part of version identity.
    hooks = models.JSONField(default=list, blank=True)

    agent_settings = models.ForeignKey(SettingsModel,default=None,null=True,on_delete=models.SET_NULL,related_name="related_agent_versions")

    version_number = models.IntegerField(default=0)
    commit = models.CharField(max_length=1024, default="")
    hash = models.CharField(max_length=1024, default="")

    class Meta:
        unique_together = ("agent", "version_number")

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for value in id_values(self, previous, "agent"):
            keys.append(relation_key(self, "agent", value))
        return keys

    def get_or_create_session(
        self,
        name: Optional[str] = None,
        description: Optional[str] = "",
        display_name: Optional[str] = None,
        workspace: Optional[WorkspaceModel] = None,
        parent_session_version: SessionVersionModel | None = None,
        session_type: str = "",
        group_key: str = "",
        settings_inherit: bool = False,
        settings: Optional["SettingsModel"] = None,
        settings_overrides: Optional[dict] = None,
    ) -> SessionVersionModel:
        """Get or create a session for this agent version.

        Args:
            name: Unique session name. Auto-generated if omitted.
            display_name: Human-readable display name.
            group_key: Non-unique grouping key (``domain:task``) for sessions
                doing the same kind of work. Stored on ``SessionModel``,
                never part of the uniqueness lookup.
            workspace: Workspace directory for the session.
            parent_session_version: Optional parent session version to inherit from.
            session_type: SessionType value describing the session's purpose
                (e.g. "session", "subsession", "subtask_delegate"). Empty
                keeps the SessionModel default.
            settings_inherit: When ``True`` and the parent has session settings,
                clone them onto the child (with ``settings_overrides`` applied
                on top). Same-agent forks only — a different-agent child must
                not shadow its own agent settings with the parent's.
            settings: An explicit, fully-formed settings row to attach. Takes
                precedence over inheritance/overrides.
            settings_overrides: Field overrides applied on top of the inherited
                parent settings, or on top of a blank row when not inheriting.

        Returns:
            The existing or newly created SessionVersionModel.
        """
        from server.models.sessions.session import SessionModel
        from server.models.sessions.session_version import SessionVersionModel

        if not workspace and parent_session_version:
            workspace = parent_session_version.workspace
        parent_instance = parent_session_version.session if parent_session_version else None
        if not name:
            name = f"p{parent_instance.pk}:{self.agent.name}" if parent_instance else f"default:{self.agent.name}"

        if not display_name:
            display_name = f"{self.agent.name}"

        # Resolve the child's settings *before* creating the version so they can
        # ride along in ``defaults`` — SessionVersionModel is immutable once it
        # has a pk, so a post-create ``.update()`` would be the only alternative.
        child_settings = self._resolve_child_settings(
            parent_session_version, settings_inherit, settings, settings_overrides
        )

        session_defaults = dict(
            parent_session=parent_instance,
            group_key=group_key or "",
        )
        if session_type:
            session_defaults["session_type"] = session_type

        # ``parent_session`` belongs in the *lookup*, not only in ``defaults``.
        # As a default it applied on create alone, so a second caller reusing
        # the name got back the first caller's session — two projects each
        # naming a session "research" shared one row, one turn_count and one
        # message chain.  ``None`` is translated to IS NULL, which also scopes
        # top-level sessions correctly.
        session, created = SessionModel.objects.get_or_create(
            name=name,
            parent_session=parent_instance,
            defaults=session_defaults,
        )
        # Backfill a pre-existing singleton (e.g. an assistant session created
        # before group keys existed) once, without overwriting a deliberate
        # different grouping.
        if not created and group_key and not session.group_key:
            session.atomic_update(group_key=group_key)

        session_version:SessionVersionModel = session.latest_session_version
        aiv_created = False
    
        if not session_version or (session_version.pinned_agent_version or session_version.agent.latest_agent_version) != self or session_version.session != session or session_version.workspace != workspace:
            session_version, aiv_created = SessionVersionModel.objects.get_or_create(
                agent=self.agent,
                description=description,
                session=session,
                workspace=workspace,
                display_name=display_name,
                pinned_agent_version=self,
                defaults=dict(
                    parent_session = parent_session_version.session if parent_session_version else None,
                    parent_session_version=parent_session_version,
                    session_settings=child_settings,
                    # Pin new sessions to the creating AgentVersion so later
                    # reload_all runs don't shift system prompt / tool schemas
                    # mid-conversation (KV-cache prefix stability).  Upgrades
                    # happen explicitly after compaction or via the UI banner.
                ),
            )
        if  aiv_created and session_version:
            session.latest_session_version = session_version
            session.save()

        if parent_session_version:
            parent_session_version.child_session_versions.add(session_version)

        return session_version

    def _resolve_child_settings(
        self,
        parent_session_version: SessionVersionModel | None,
        settings_inherit: bool,
        settings: Optional["SettingsModel"],
        settings_overrides: Optional[dict],
    ) -> Optional["SettingsModel"]:
        """Build the settings row for a newly created child session.

        Precedence: an explicit ``settings`` row wins; otherwise the parent's
        settings are cloned (only when ``settings_inherit``) with overrides on
        top; otherwise a blank row carrying just the overrides.
        """
        if settings is not None:
            return settings
        if settings_inherit and parent_session_version and parent_session_version.session_settings:
            return self.clone_settings(
                parent_session_version.session_settings, **(settings_overrides or {})
            )
        if settings_overrides:
            row = SettingsModel(**settings_overrides)
            row.save()
            return row
        return None

    def get_runtime(self) -> Agent:
        """Return a runtime Agent pinned to this version."""
        return Agent(agent_model=self.agent, pinned_agent_version=self)

    def tasks(self) -> QuerySet:
        """Return task versions classified as TASK type."""
        # Deterministic order: the tools/tasks/commands arrays are rendered
        # into the LLM request, so their order is part of the prefix-cache
        # key.  The M2M join has no inherent order (nondeterministic on
        # MySQL) — sort by definition name so the same tool set always
        # serialises to the same bytes.
        return self.task_versions.select_related("task_definition").filter(
            task_type=TaskType.TASK
        ).order_by("task_definition__name", "pk")

    def tools(self) -> QuerySet:
        """Return task versions classified as TOOL type."""
        # Deterministic order: see tasks() — prompt prefix stability.
        return self.task_versions.select_related("task_definition").filter(
            task_type=TaskType.TOOL
        ).order_by("task_definition__name", "pk")

    def commands(self) -> QuerySet:
        """Return task versions classified as COMMAND type."""
        # Deterministic order: see tasks() — prompt prefix stability.
        return self.task_versions.select_related("task_definition").filter(
            task_type=TaskType.COMMAND
        ).order_by("task_definition__name", "pk")

    def skills(self):
        """Return all skill versions available to this agent version."""
        return self.skill_versions

    def _extends_for_setting(self, name: str) -> list["AgentVersionModel"]:
        """Parents allowed to contribute *name*.

        Mixins are partial bundles: they supply parameters, tools and tasks,
        but never an agent identity or a prompt. Without this filter a child
        with no own prompt — or a version whose settings row was deleted —
        inherits the mixin's placeholder body ("This mixin can not run
        standalone...") as its live system prompt.
        """
        parents = list(self.extends_agent_versions.all())
        if name in ("system_prompt", "task_prompt"):
            return [
                parent for parent in parents
                if getattr(parent, "visibility", None) != AgentVisibility.MIXIN
            ]
        return parents

    def _cached_agent_settings(self) -> Optional["SettingsModel"]:
        """This version's settings snapshot, from the immutable cache.

        Falls back to the already-loaded FK instance when the caller
        fetched this version with ``select_related("agent_settings")``
        (zero queries either way for scalar settings).  *None* when the
        version has no settings row — callers treat that as "inherit".
        """
        loaded = self._state.fields_cache.get("agent_settings")
        if loaded is not None:
            return loaded
        if self.agent_settings_id is None:
            return None
        try:
            return SettingsModel.objects.cached_get(self.agent_settings_id)
        except SettingsModel.DoesNotExist:
            return None

    def resolve_setting(self, name: str) -> Any:
        """Resolve a setting value, walking the agent inheritance chain.

        A ``+`` element in a list setting is a placeholder that expands to the
        resolved list of every parent in the ``extends`` chain (in order).
        Multiple parents are merged instead of one clobbering the others; a
        stray ``+`` with no parents resolves to nothing.
        """
        # ``agent_settings`` is nullable (SET_NULL when a settings row is
        # deleted), so resolve from a missing snapshot as "inherit from the
        # parent", not as an AttributeError.
        value = getattr(self._cached_agent_settings(), name, None)
        if value is None:
            # No own value: inherit the first parent's resolved value.
            visited = {self.pk}
            for parent in self._extends_for_setting(name):
                if parent.pk in visited:
                    continue
                visited.add(parent.pk)
                parent_value = parent.resolve_setting(name)
                if parent_value is not None:
                    return parent_value
            return None
        if isinstance(value, (str, int, bool, float, GenericContent, BaseModel)):
            return value
        if isinstance(value, dict):
            return value
        if not isinstance(value, list):
            raise Exception(
                f"_get_agent_setting does not yet support type of '{name}': {type(value)}"
            )

        value = list(value)
        if "+" not in value:
            return value

        # Collect the resolved lists of all parents (recursively merged).
        inherited = []
        visited = {self.pk}
        for parent in self._extends_for_setting(name):
            if parent.pk in visited:
                continue
            visited.add(parent.pk)
            parent_value = parent.resolve_setting(name)
            if isinstance(parent_value, list):
                inherited.extend(item for item in parent_value if item != "+")
            elif parent_value is not None:
                inherited.append(parent_value)

        # Replace the first ``+`` with the inherited items; drop any others.
        result = []
        replaced = False
        for item in value:
            if item == "+":
                if not replaced:
                    result.extend(inherited)
                    replaced = True
                continue
            result.append(item)
        if not replaced:
            result = [item for item in value if item != "+"] + inherited
        return result

    def clone_settings(self, settings: "SettingsModel", **overrides: Any) -> "SettingsModel":
        """Create a fresh immutable SettingsModel row copying *settings'* fields.

        ``SettingsModel`` instances are immutable (``save`` raises once a pk is
        set), so forks can not share the parent's exact row — a fork must get its
        own snapshot row with the same field values.  ``overrides`` are applied
        on top (e.g. ``auto_compact_max_tokens=0`` to stop a fork from re-forking).
        """
        clone = SettingsModel()
        for field in SettingsModel._meta.fields:
            name = field.name
            if name in ("id", "created_at", "updated_at"):
                continue
            if getattr(field, "auto_created", False):
                continue
            try:
                setattr(clone, field.attname, getattr(settings, field.attname))
            except Exception:  # pylint: disable=broad-exception-caught
                continue
        for name, value in overrides.items():
            setattr(clone, name, value)
        clone.save()
        return clone


    def collect_system_prompts(self) -> list[str]:
        """Collect all system prompts from this agent and its ancestors.

        Returns a list of system prompts in inheritance order (parent first,
        then child), excluding empty prompts. This allows child agents to
        inherit and extend parent system prompts when inheritSystemPrompt
        is enabled.

        The inheritSystemPrompt flag on THIS agent controls whether parent
        prompts are included. If false, only this agent's own prompt is returned.
        """
        prompts: list[str] = []
        settings = self._cached_agent_settings()

        # Check if THIS agent inherits parent system prompts
        if getattr(settings, "inherit_system_prompt", False):
            # Walk the extends chain recursively (parent first). Mixins are
            # partial bundles — their bodies are placeholders, not prompts —
            # and must never become SYSTEM messages via inheritance.
            for extends_agent_version in self.extends_agent_versions.all():
                if getattr(extends_agent_version, "visibility", None) == AgentVisibility.MIXIN:
                    continue
                prompts.extend(extends_agent_version.collect_system_prompts())

        # Add this agent's own system prompt (if non-empty)
        sp = getattr(settings, "system_prompt", None)
        if sp:
            if isinstance(sp, GenericContent):
                text = sp.get()
            else:
                text = str(sp)
            text = text.strip()
            if text:
                prompts.append(text)

        return prompts

    def collect_session_bootstraps(self) -> list[str]:
        """Collect non-empty ``sessionBootstrap`` templates, parents first."""
        out: list[str] = []
        seen: set[int] = set()

        def walk(version: "AgentVersionModel") -> None:
            if version.pk in seen:
                return
            seen.add(version.pk)
            for parent in version.extends_agent_versions.all():
                walk(parent)
            content = getattr(version._cached_agent_settings(), "session_bootstrap", None)
            if content is not None:
                text = content.get() if isinstance(content, GenericContent) else str(content)
                if text.strip():
                    out.append(text.strip())

        walk(self)
        return out

    def resolve_property(self, name: str) -> Any:
        """Resolve a property value, walking the agent inheritance chain."""
        # Free-form properties are optional; an undeclared one means "inherit
        # from the parent chain", not "raise AttributeError".
        value = getattr(self, name, None)
        if value is None:
            visited = {self.pk}
            for parent in self.extends_agent_versions.all():
                if parent.pk in visited:
                    continue
                visited.add(parent.pk)
                # Mixin agents are partial bundles: their visibility must not
                # propagate to inheritors (a mixin is not a real agent identity).
                if name == "visibility" and getattr(parent, "visibility", None) == "mixin":
                    continue
                parent_value = parent.resolve_property(name)
                if parent_value is not None:
                    return parent_value
            return None
        if isinstance(value, (str, int, bool, float, GenericContent)):
            return value
        if not isinstance(value, list):
            raise Exception(
                f"resolve_property does not yet support type of '{name}': {type(value)}"
            )

        value = list(value)
        if "+" not in value:
            return value

        inherited = []
        visited = {self.pk}
        for parent in self.extends_agent_versions.all():
            if parent.pk in visited:
                continue
            visited.add(parent.pk)
            if name == "visibility" and getattr(parent, "visibility", None) == "mixin":
                continue
            parent_value = parent.resolve_property(name)
            if isinstance(parent_value, list):
                inherited.extend(item for item in parent_value if item != "+")
            elif parent_value is not None:
                inherited.append(parent_value)

        result = []
        replaced = False
        for item in value:
            if item == "+":
                if not replaced:
                    result.extend(inherited)
                    replaced = True
                continue
            result.append(item)
        if not replaced:
            result = [item for item in value if item != "+"] + inherited
        return result

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Prevent updates to existing AgentVersionModel instances."""
        if self.pk:
            raise ValidationError(f"You may not edit an existing {self._meta.model_name}")
        super().save(*args, **kwargs)
        cache_immutable_instance(self)

    def __str__(self) -> str:
        return f"{self.agent.name} v{self.version_number}"
