"""Per-process cache for immutable version/snapshot rows.

The version models (``AgentVersionModel``, ``TaskDefinitionVersion``,
``SkillModelVersion``, ``SessionVersionModel``) and ``SettingsModel``
snapshots raise on save-after-create, so a row fetched once can be served
from memory forever — within one process.  This is deliberately **not**
Redis-backed (unlike ``GenericContent``): these rows are small, few, and
re-resolved constantly by the runtime wrappers in every worker, so a
per-process LRU captures nearly all of the benefit without a round-trip.

What is cached is a deep-copied snapshot of the concrete fields, never the
model instance itself.  Every hit materialises a *fresh* instance from the
snapshot.  That matters: runtime code mutates fetched version instances in
memory (the copy-on-write ``pk = None; save()`` trick in
``runtime/session/session.py``), and a shared instance would corrupt the
cache for every other caller.

Invalidation: populate on ``save()``/``bulk_create()`` (see the models'
``save()`` overrides and ``ImmutableQuerySet``), evict on queryset
``update()``/``delete()``/``bulk_update()`` and on instance ``delete()``
(see ``ImmutableModelMixin``).  Paths that bypass the ORM queryset API
(raw SQL, ``bulk_update`` on an unrelated manager) are not hooked — rows
changed that way serve stale snapshots until the process restarts.
"""
from __future__ import annotations

import copy
import threading
from typing import Any

from cachetools import LRUCache
from django.db import models

#: Per-model cache size.  Settings snapshots are the numerous ones
#: (~142k historical rows), but the concurrently-live set is small.
IMMUTABLE_CACHE_MAXSIZE = 1024

_caches: dict[type, LRUCache] = {}
# RLock: helpers like ``clear_immutable_cache`` hold the lock while calling
# ``_cache_for``, which takes it again.
_lock = threading.RLock()


def _cache_for(model_cls: type) -> LRUCache:
    with _lock:
        cache = _caches.get(model_cls)
        if cache is None:
            cache = LRUCache(maxsize=IMMUTABLE_CACHE_MAXSIZE)
            _caches[model_cls] = cache
        return cache


def _snapshot(instance: models.Model) -> dict[str, Any]:
    return {
        field.attname: copy.deepcopy(getattr(instance, field.attname))
        for field in instance._meta.concrete_fields
    }


def _materialise(model_cls: type, snapshot: dict[str, Any]) -> Any:
    instance = model_cls(**copy.deepcopy(snapshot))
    instance._state.adding = False
    return instance


def cache_immutable_instance(instance: models.Model) -> None:
    """Store a snapshot of *instance*'s concrete fields under its pk."""
    if instance.pk is None:
        return
    cache = _cache_for(type(instance))
    snapshot = _snapshot(instance)
    with _lock:
        cache[instance.pk] = snapshot


def evict_immutable(model_cls: type, pk: Any) -> None:
    if pk is None:
        return
    cache = _cache_for(model_cls)
    with _lock:
        cache.pop(pk, None)


def clear_immutable_cache(model_cls: type) -> None:
    """Drop every cached snapshot for *model_cls* (tests, maintenance)."""
    with _lock:
        _cache_for(model_cls).clear()


def fetch_immutable(model_cls: type, pk: Any) -> Any:
    """Return the row *pk* of *model_cls*, from cache when possible.

    Returns *None* when *pk* is *None*.  Raises ``model_cls.DoesNotExist``
    when no such row exists (same contract as ``objects.get(pk=...)``).
    The first (uncached) caller gets the DB instance itself; later callers
    get a fresh instance materialised from the cached snapshot.
    """
    if pk is None:
        return None
    cache = _cache_for(model_cls)
    with _lock:
        snapshot = cache.get(pk)
        if snapshot is not None:
            return _materialise(model_cls, snapshot)
    instance = model_cls.objects.get(pk=pk)
    cache_immutable_instance(instance)
    return instance


class ImmutableQuerySet(models.QuerySet):
    """Queryset that keeps the immutable cache coherent for bulk writes.

    ``update()``/``delete()`` first collect the affected pks (one extra
    query on rare write paths), then evict them after the write lands.
    """

    def _pks(self) -> list[Any]:
        return list(self.values_list("pk", flat=True))

    def update(self, **kwargs: Any) -> int:
        pks = self._pks()
        updated = super().update(**kwargs)
        for pk in pks:
            evict_immutable(self.model, pk)
        return updated

    def delete(self):  # noqa: D102 - mirrors QuerySet.delete
        pks = self._pks()
        result = super().delete()
        for pk in pks:
            evict_immutable(self.model, pk)
        return result

    def bulk_create(self, objs, **kwargs):  # noqa: D102 - mirrors QuerySet.bulk_create
        created = super().bulk_create(objs, **kwargs)
        for obj in created:
            cache_immutable_instance(obj)
        return created

    def bulk_update(self, objs, fields, **kwargs):  # noqa: D102 - mirrors QuerySet.bulk_update
        updated = super().bulk_update(objs, fields, **kwargs)
        for obj in objs:
            evict_immutable(type(obj), obj.pk)
        return updated


class ImmutableManager(models.Manager.from_queryset(ImmutableQuerySet)):
    """Default manager for immutable version models (see module docstring)."""

    def cached_get(self, pk: Any) -> Any:
        """``fetch_immutable`` bound to this manager's model."""
        return fetch_immutable(self.model, pk)


class ImmutableModelMixin:
    """Evict the instance's cache entry on ``delete()`` (queryset deletes
    handled by ``ImmutableQuerySet``; the collector path used by
    ``instance.delete()`` does not reliably pass through it)."""

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        pk = self.pk  # Django nulls the pk after deletion.
        result = super().delete(*args, **kwargs)
        evict_immutable(type(self), pk)
        return result
