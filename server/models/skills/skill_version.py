from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import models

from server.models.immutable_cache import (
    ImmutableManager,
    ImmutableModelMixin,
    cache_immutable_instance,
)
from server.models.observables import ObservableMixin
from runtime.observable_keys import id_values, relation_key, row_key


class SkillModelVersion(ImmutableModelMixin, ObservableMixin, models.Model):
    """A specific versioned snapshot of a skill's configuration."""

    objects = ImmutableManager()


    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    skill = models.ForeignKey("server.SkillModel",default=None,null=True,on_delete=models.CASCADE,related_name="versions")

    description = models.TextField(max_length=1024, default="")
    commit = models.TextField(max_length=1024, default="")

    path = models.CharField(default="", max_length=255, help_text="")
    version_number = models.IntegerField(default=0)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for value in id_values(self, previous, "skill"):
            keys.append(relation_key(self, "skill", value))
        return keys

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Prevent updates to existing SkillModelVersion instances."""
        if self.pk:
            raise ValidationError(f"You may not edit an existing {self._meta.model_name}")
        super().save(*args, **kwargs)
        cache_immutable_instance(self)

