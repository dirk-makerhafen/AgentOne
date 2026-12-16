"""Abstract base model with dirty-field tracking and observability."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from dirtyfields import DirtyFieldsMixin
from dirtyfields.dirtyfields import reset_state
from django.core.exceptions import ValidationError
from django.core.files import File
from django.db import models
from django.db.models.expressions import BaseExpression, Combinable
from django.utils import timezone

from server.models.observables import ObservableMixin

#: Types whose values can be shared between an instance and its
#: ``_original_state`` snapshot: they cannot be mutated in place, so a copy
#: buys nothing.  Anything else (dict/list/set from JSON fields, FieldFile
#: leftovers, custom mutable types) is deep-copied exactly as dirtyfields
#: does.
_IMMUTABLE_STATE_TYPES = (
    str, bytes, int, float, bool, type(None),
    datetime, date, time, timedelta, Decimal, UUID, Enum,
)


def _copy_state_value(value: Any) -> Any:
    """Snapshot one field value for dirty tracking, copying only mutables."""
    if isinstance(value, _IMMUTABLE_STATE_TYPES):
        return value
    return deepcopy(value)


class BaseModel(ObservableMixin, DirtyFieldsMixin, models.Model):
    """Abstract base model providing created/updated timestamps and dirty-field
    tracking for partial updates."""

    created_at: datetime = models.DateTimeField(editable=False, auto_now_add=True)
    updated_at: datetime = models.DateTimeField(editable=False, auto_now=True)

    class Meta:
        abstract = True

    def _as_dict(self, check_relationship, include_primary_key=True):
        """Capture field state like ``DirtyFieldsMixin._as_dict``, cheaply.

        Mirrors dirtyfields' implementation (re-verify after upgrading the
        package) but shares immutable scalar values instead of deepcopying
        every one: on large result sets the per-instance deepcopy dominated
        model-loading cost while only mutable containers need the copy.
        """
        all_field: dict[str, Any] = {}
        deferred_fields = self.get_deferred_fields()
        for field in self._meta.concrete_fields:
            field_names_to_check = [field.name, field.get_attname()]
            if self.FIELDS_TO_CHECK and not any(
                name in self.FIELDS_TO_CHECK for name in field_names_to_check
            ):
                continue
            if field.primary_key and not include_primary_key:
                continue
            if field.remote_field and not check_relationship:
                continue
            if field.get_attname() in deferred_fields:
                continue
            field_value = getattr(self, field.attname)
            if isinstance(field_value, File):
                field_value = field_value.name
            if isinstance(field_value, (BaseExpression, Combinable)):
                continue
            try:
                field_value = field.to_python(field_value)
            except ValidationError:
                pass
            if isinstance(field_value, memoryview):
                field_value = bytes(field_value)
            all_field[field.name] = _copy_state_value(field_value)
        return all_field

    def save(self, *args: Any, **kwargs: Any) -> Any:
        """Save the model, tracking dirty fields for partial updates.

        Only fields that have changed are included in ``update_fields``, which
        reduces unnecessary DB writes.
        """
        now = timezone.now()
        if not self.pk and self.created_at is None:
            self.created_at = now

        dirty_fields = self.get_dirty_fields(check_relationship=True)
        self.updated_at = now

        if self.pk is not None:
            if "update_fields" not in kwargs:
                fields_to_update = list(dirty_fields.keys())
                if "updated_at" not in fields_to_update:
                    fields_to_update.append("updated_at")
                if fields_to_update:
                    kwargs["update_fields"] = fields_to_update
            elif "updated_at" not in kwargs["update_fields"]:
                kwargs["update_fields"].append("updated_at")

        result = super().save(*args, **kwargs)
        reset_state(
            sender=self.__class__,
            instance=self,
            update_fields=kwargs.get("update_fields", []),
        )
        return result
