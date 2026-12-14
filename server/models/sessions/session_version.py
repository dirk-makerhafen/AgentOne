from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import models

from server.models.agents.agent import AgentModel
from server.models.agents.agent_version import AgentVersionModel
from server.models.base_model import BaseModel
from server.models.immutable_cache import (
    ImmutableManager,
    ImmutableModelMixin,
    cache_immutable_instance,
)
from server.models.sessions.session import SessionModel
from runtime.observable_keys import id_values, relation_key, row_key


class SessionVersionModel(ImmutableModelMixin, BaseModel):
    """A versioned snapshot of a session's configuration and agent binding."""

    objects = ImmutableManager()


    session = models.ForeignKey(SessionModel, on_delete=models.CASCADE, related_name="related_session_versions")
    agent = models.ForeignKey(AgentModel, on_delete=models.CASCADE, related_name="related_session_versions")
    pinned_agent_version = models.ForeignKey(AgentVersionModel,on_delete=models.CASCADE,related_name="related_session_versions",default=None,null=True,blank=True)

    parent_session = models.ForeignKey("SessionModel",on_delete=models.CASCADE,related_name="created_session_versions",default=None,null=True,blank=True)
    parent_session_version = models.ForeignKey("self",on_delete=models.CASCADE,related_name="created_session_versions",default=None,null=True,blank=True)
    workspace = models.ForeignKey("server.WorkspaceModel",on_delete=models.CASCADE,related_name="related_session_versions",default=None,null=True,blank=True)

    name = models.CharField(max_length=255, default="", blank=True)
    display_name = models.CharField(max_length=2048, default=None, blank=True, null=True)
    description = models.TextField(max_length=65500, default="", blank=True)

    child_session_versions = models.ManyToManyField("self", related_name="parent_session_versions", default=None, blank=True, symmetrical=False)
    session_settings = models.ForeignKey("server.SettingsModel",on_delete=models.SET_NULL,default=None,null=True,blank=True,related_name="related_instance_versions")
    version_number = models.IntegerField(default=0)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("session", "agent", "parent_session", "workspace"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys

    def get_runtime(self):
        """Return a runtime Session wrapper pinned to this version."""
        from runtime.session.session import Session
        return Session(session_model=self.session, pinned_session_version=self)

    def unresolved_aimodel(self):
        """The AiModel pinned by this version's settings, or *None*.

        Session settings win, then the agent's settings.  Deliberately does
        NOT fall back to the user's Default Model (that resolution goes through
        the model picker, which can recurse back into provider rate-limit
        accounting).
        """
        try:
            return self.get_runtime().unresolved_aimodel()
        except Exception:  # pylint: disable=broad-exception-caught  # defensive
            return None

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Prevent updates to existing SessionVersionModel instances."""
        if self.pk:
            raise ValidationError(f"You may not edit an existing {self._meta.model_name}")
        super().save(*args, **kwargs)
        cache_immutable_instance(self)

    def __str__(self) -> str:
        return (
            f"<AgentInstance#{self.session.pk}'{self.session.name}'"
            f"__AgentInstanceVersion#{self.pk}>"
        )
