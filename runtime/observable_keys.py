"""Live-UI key grammar.

A key names one *observable view* of the data: a row, a foreign-key scoped
list, a root list, or a filter variant of one of those.  Models build their own
key list in ``observable_keys(previous=None)``; there is no dispatch table and
no introspection, so a model's invalidation policy lives next to its fields.

Grammar
-------

    <Model>:<pk>                          one row
    <Model>.<field>:<id>                  a foreign-key scoped list
    <Model>.root                          rows with no parent set
    <key>@<field>:<value>                 explicit filter variant

Keys never contain ``[``, ``,`` or whitespace: htmx tokenises ``hx-trigger`` on
those and the key is used verbatim as an event name.

``previous`` is a mapping of field name/attname to the value the row had before
the write (usually ``get_dirty_fields()`` output).  It is only needed to publish
the *old* side of a transition: a row that moved out of a list must invalidate
that list too.
"""
from __future__ import annotations

from typing import Any

from django.db.models import Model

__all__ = [
    "observable_keys",
    "partial_row_keys",
    "row_key",
    "relation_key",
    "root_key",
    "values_for",
    "id_values",
    "previous_value",
    "val",
]


def _model_name(model: type[Model] | Model | str) -> str:
    if isinstance(model, str):
        return model
    return getattr(model, "__name__", type(model).__name__)


def row_key(model: type[Model] | str, pk: int | None) -> str:
    return f"{_model_name(model)}:{pk}"


def relation_key(model: type[Model] | str, field: str, value: Any) -> str:
    return f"{_model_name(model)}.{field}:{val(value)}"


def root_key(model: type[Model] | str) -> str:
    return f"{_model_name(model)}.root"


def val(value: Any) -> str:
    """Render a value the way keys carry it (bool -> true/false, enum -> value)."""
    value = getattr(value, "value", value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def previous_value(
    previous: dict[str, Any] | None, field: str, default: Any = None
) -> Any:
    """Value ``field`` had before the write, or ``default`` when unchanged."""
    if not previous:
        return default
    if field in previous:
        return previous[field]
    attname = f"{field}_id"
    if attname in previous:
        return previous[attname]
    return default


def values_for(current: Any, previous: dict[str, Any] | None, field: str) -> list[Any]:
    """Current value plus the previous one when it changed (deduplicated)."""
    out: list[Any] = []
    for value in (current, previous_value(previous, field)):
        if value is None or value == "":
            continue
        if value not in out:
            out.append(value)
    return out


def id_values(instance: Any, previous: dict[str, Any] | None, field: str) -> list[Any]:
    """Current and previous id of a foreign key (deduplicated, no ``None``)."""
    return values_for(getattr(instance, f"{field}_id", None), previous, field)


def partial_row_keys(instance) -> list[str]:
    """Keys for a deliberate partial publish of one row.

    Callers that suppress the normal ``save()`` publish (streaming token
    flushes, token-count corrections) use this instead of an inline
    ``f"Model:{pk}"`` string.  The model-wide key is intentionally omitted so a
    1 Hz token update cannot refetch every list that watches the bare model.
    """
    return [row_key(type(instance), instance.pk)]


def observable_keys(instance, previous: dict[str, Any] | None = None) -> list[str]:
    """Full key list for one change: the bare model key plus the row's policy."""
    keys = [type(instance).__name__]
    keys.extend(instance.observable_keys(previous))
    return list(dict.fromkeys(key for key in keys if key))
