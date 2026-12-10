"""Read-side observable data.

Every method returns an :class:`ObservableList` (evaluated rows + the exact
event keys that invalidate them) or an :class:`ObservableValue`.  The queryset
never escapes: arbitrary ``.filter()`` on a "live" list would produce data that
nothing publishes for, which is the bug this package exists to prevent.

If a view needs another live shape, add a method — the filter and its key are
written next to each other, which keeps them in sync.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db.models import Model, QuerySet

from runtime.observable_keys import relation_key, root_key, row_key
from runtime.observable_queries.observer import subscribe

#: Read-side alias for the shared key grammar.  Both sides build the same
#: strings, so a list cannot subscribe to a spelling the writer never emits.
pk_key = row_key

__all__ = [
    "ObservableBase",
    "ObservableList",
    "ObservableValue",
    "RowObservables",
    "pk_key",
    "relation_key",
    "root_key",
]


@dataclass(frozen=True)
class ObservableList:
    """Rows plus the keys whose events mean "refetch this list"."""

    model: type[Model]
    rows: tuple[Model, ...]
    keys: tuple[str, ...]


@dataclass(frozen=True)
class ObservableValue:
    """A single derived value (a count, a total) plus its invalidation keys."""

    value: Any
    keys: tuple[str, ...]


class ObservableBase:
    """Helpers shared by all domain APIs."""

    model: type[Model] | None = None

    def _list(self, queryset: QuerySet, *keys: str) -> ObservableList:
        # Keys are known before the rows (they are a pure function of the
        # method's arguments) and querysets are lazy, so subscribing here
        # closes the read/registration race: the tab is watching before the
        # SELECT runs.
        subscribe(keys)
        return ObservableList(queryset.model, tuple(queryset), tuple(keys))

    def _value(self, compute: Any, *keys: str) -> ObservableValue:
        subscribe(keys)
        value = compute() if callable(compute) else compute
        return ObservableValue(value, tuple(keys))


class RowObservables(ObservableBase):
    """Fallback API for rows that the UI observes by primary key only."""

    def __init__(self, model: type[Model]):
        self.model = model

    def by_pk(self, pk: int) -> ObservableList:
        return self._list(self.model.objects.filter(pk=pk), pk_key(self.model, pk))
