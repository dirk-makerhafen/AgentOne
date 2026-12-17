"""ORM -> UI event publishing.

There is no observer registry of callbacks any more. A model publishes an
explicit list of keys (see :mod:`runtime.observable_keys`); each connected tab
registers the keys it currently renders; Redis fans the event out to exactly
those tabs.

Structures
----------

``agentone:sse:watch:<client>``  ZSET    key -> generation  (TTL, heartbeat)
``agentone:sse:keys:<key>``      SET     client ids         (reverse index)
``agentone:sse:gen:<client>``    STRING  current page generation
``agentone:sse:seq``             STRING  global publish sequence
``agentone:sse:keyseq:<key>``    STRING  per-key publish sequence (TTL)
``agentone:sse:seq:<client>``    STRING  sequence a page was rendered at
``agentone:sse:<client>``        CHANNEL one per connected tab

The watch set is server-authoritative: a page render starts a new generation,
every rendered component registers the keys it read under that generation, and
starting the next generation prunes the previous one.  The browser never
decides what to watch.  Heartbeats refresh the TTLs; a hard-killed tab expires
within ``WATCH_TTL`` and its reverse-index entries are pruned during the next
fan-out.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
from contextlib import contextmanager
from typing import Any, Iterator

import redis
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.utils import timezone

log = logging.getLogger(__name__)

WATCH_PREFIX = "agentone:sse:watch:"
KEYS_PREFIX = "agentone:sse:keys:"
CLIENT_PREFIX = "agentone:sse:"
GEN_PREFIX = "agentone:sse:gen:"
SEQ_KEY = "agentone:sse:seq"
SEQ_PREFIX = "agentone:sse:seq:"
KEYSEQ_PREFIX = "agentone:sse:keyseq:"
#: Per-key sequences only need to outlive a component ETag cache entry
#: (``webui.core.components`` keeps entries for two minutes); an hour-long
#: TTL refreshed on every publish bounds the cardinality of row keys.
KEYSEQ_TTL = 3600

#: Seconds a watch registration survives without a heartbeat.
WATCH_TTL = 60
#: Reverse-index sets expire too; every heartbeat refreshes them alongside the
#: watch set, so a live tab can never be dropped by the TTL.
KEYS_TTL = 300

_client: redis.Redis | None = None

#: When set, model writes do not publish live-UI events.  Bulk loaders
#: (``reload_all``) use this so thousands of row upserts do not each pay for a
#: Redis fan-out; they publish one aggregate event and bump the catalog
#: version once when they are done.
_SUPPRESS_EVENTS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "agentone_suppress_observable_events", default=False
)


@contextmanager
def suppress_observable_events() -> Iterator[None]:
    """Silence live-UI publishing for writes inside the block.

    Scoped per context (contextvar), so concurrent workers and threads keep
    publishing normally.
    """
    token = _SUPPRESS_EVENTS.set(True)
    try:
        yield
    finally:
        _SUPPRESS_EVENTS.reset(token)


def observable_events_suppressed() -> bool:
    """Whether the current context asked model writes to stay quiet."""
    return _SUPPRESS_EVENTS.get()


def get_redis() -> redis.Redis:
    """Return a shared Redis client (lazily created)."""
    global _client
    if _client is None:
        _client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _client


def _norm(value: Any) -> Any:
    """Normalise a foreign-key value or enum member to what keys carry."""
    if value is None:
        return None
    value = getattr(value, "pk", value)
    return getattr(value, "value", value)


# ---------------------------------------------------------------------------
# client registry
# ---------------------------------------------------------------------------

def _watch_key(client_id: str) -> str:
    return WATCH_PREFIX + client_id


def watch_keys(client_id: str) -> list[str]:
    return get_redis().zrange(_watch_key(client_id), 0, -1)


_SAFE_KEY = re.compile(r"^[^\s,\[\]]+$")


def _safe_keys(keys) -> list[str]:
    """Drop keys that cannot be SSE event names inside an ``hx-trigger``."""
    return [
        key for key in dict.fromkeys(keys)
        if key and len(key) <= 200 and _SAFE_KEY.match(key)
    ]


def begin_generation(client_id: str) -> int:
    """Start a new page render for one tab and prune the previous one.

    Keys registered under an older generation are removed from the reverse
    index, so navigating away from a page cannot leave the tab subscribed to
    it.  Returns the new generation.
    """
    r = get_redis()
    generation = int(r.incr(GEN_PREFIX + client_id))
    # The generation key outlives the watch set, but a hard expiry could reset
    # the counter below keys that are still registered.  Never go backwards.
    top = r.zrange(_watch_key(client_id), -1, -1, withscores=True)
    if top and int(top[0][1]) >= generation:
        generation = int(top[0][1]) + 1
        r.set(GEN_PREFIX + client_id, generation)
    r.expire(GEN_PREFIX + client_id, WATCH_TTL * 10)
    if generation > 1:
        stale = [
            key for key, score in r.zrange(_watch_key(client_id), 0, -1, withscores=True)
            if int(score) < generation
        ]
        if stale:
            with r.pipeline() as pipe:
                for key in stale:
                    pipe.srem(KEYS_PREFIX + key, client_id)
                pipe.zremrangebyscore(_watch_key(client_id), "-inf", generation - 1)
                pipe.execute()
    return generation


def register_keys(client_id: str, generation: int, keys) -> list[str]:
    """Subscribe one tab to the keys a component rendered, under ``generation``.

    Registrations from an older generation are ignored: they belong to a page
    the tab already navigated away from.  Returns the keys actually stored.
    """
    keys = _safe_keys(keys)
    if not keys:
        return []
    r = get_redis()
    current = r.get(GEN_PREFIX + client_id)
    if current is not None and int(current) > int(generation):
        return []
    with r.pipeline() as pipe:
        pipe.zadd(_watch_key(client_id), {key: generation for key in keys})
        pipe.expire(_watch_key(client_id), WATCH_TTL)
        for key in keys:
            pipe.sadd(KEYS_PREFIX + key, client_id)
            pipe.expire(KEYS_PREFIX + key, KEYS_TTL)
        pipe.execute()
    return keys


def touch_client(client_id: str) -> None:
    """Refresh the watch and reverse-index TTLs from the heartbeat."""
    try:
        r = get_redis()
        r.expire(_watch_key(client_id), WATCH_TTL)
        r.expire(GEN_PREFIX + client_id, WATCH_TTL * 10)
        with r.pipeline() as pipe:
            for key in watch_keys(client_id):
                pipe.expire(KEYS_PREFIX + key, KEYS_TTL)
            pipe.execute()
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Failed to refresh watch TTL for %s", client_id)


def reset_client(client_id: str) -> None:
    """Forget a tab (called when the stream ends cleanly).

    A reconnect may start before the dying stream's ``finally`` runs.  In that
    case the registration belongs to the *new* stream now: deleting it here
    would leave a live connection subscribed to nothing until its reset
    refetch registers the rendered components again.  The caller unsubscribes
    its own pubsub first, so any remaining subscribers on this channel are the
    newer connection.
    """
    try:
        r = get_redis()
        channel = CLIENT_PREFIX + client_id
        subscribers = dict(r.pubsub_numsub(channel)).get(channel, 0)
        if subscribers:
            return
        for key in watch_keys(client_id):
            r.srem(KEYS_PREFIX + key, client_id)
        r.delete(_watch_key(client_id))
        r.delete(GEN_PREFIX + client_id)
        r.delete(SEQ_PREFIX + client_id)
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Failed to reset watch set for %s", client_id)


def note_render(client_id: str) -> None:
    """Record the publish sequence this page render read at."""
    try:
        r = get_redis()
        r.set(SEQ_PREFIX + client_id, r.get(SEQ_KEY) or 0, ex=WATCH_TTL * 100)
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Could not record render sequence for %s", client_id)


def take_missed(client_id: str) -> bool:
    """Consume the "events may have been published while disconnected" marker.

    The socket subscribes before calling this, so anything published after it
    is delivered live.  Anything published between the page render (which
    snapshotted the sequence) and this call was lost; returning True makes the
    stream send ``reset`` so every live component refetches.
    """
    try:
        r = get_redis()
        current = int(r.get(SEQ_KEY) or 0)
        stored = int(r.get(SEQ_PREFIX + client_id) or 0)
        r.set(SEQ_PREFIX + client_id, current, ex=WATCH_TTL * 100)
        return current > stored
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Could not compare render sequence for %s", client_id)
        # Unknown state is safer to treat as missed: one refetch, never a
        # silently stale tab.
        return True


def publish_sequence() -> int | None:
    """Current global publish sequence, or ``None`` when Redis is unavailable."""
    try:
        return int(get_redis().get(SEQ_KEY) or 0)
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Could not read publish sequence")
        return None


def key_seqs(keys) -> dict[str, int] | None:
    """Current per-key publish sequences (missing keys read as 0).

    Returns ``None`` when Redis is unavailable so callers can fail open to a
    full render instead of trusting a stale snapshot.
    """
    keys = list(dict.fromkeys(key for key in keys if key))
    if not keys:
        return {}
    try:
        values = get_redis().mget([KEYSEQ_PREFIX + key for key in keys])
    except Exception:  # pylint: disable=broad-exception-caught
        log.exception("Could not read per-key publish sequences")
        return None
    return {key: int(value or 0) for key, value in zip(keys, values)}


# ---------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------

def publish_model_event(
    keys: list[str],
    instance: Any,
    action: str = "update",
    data: dict[str, Any] | None = None,
) -> None:
    """Publish one change to every tab watching each of ``keys``.

    Deferred to ``transaction.on_commit`` so a component refetch can never read
    the pre-commit row.  Outside an explicit transaction this runs immediately.
    """
    keys = list(dict.fromkeys(key for key in keys if key))
    if not keys:
        return
    envelope = {
        "model": type(instance).__name__,
        "pk": instance.pk,
        "action": action,
        "data": data,
        "at": timezone.now().isoformat(),
    }
    transaction.on_commit(lambda: _fan_out(keys, envelope))


def _fan_out(keys: list[str], envelope: dict[str, Any]) -> None:
    try:
        r = get_redis()
        # Bump the global and per-key sequences first: a tab that refetches on
        # this event (or a component ETag check racing it) must always observe
        # a sequence newer than the render it is revalidating.  The subscriber
        # probe rides in the same pipeline: the common headless case (tasks
        # running with no tab open) publishes constantly and listens never, so
        # one round-trip instead of two matters more than the extra EXISTS.
        with r.pipeline() as pipe:
            pipe.incr(SEQ_KEY)
            for key in keys:
                pipe.incr(KEYSEQ_PREFIX + key)
                pipe.expire(KEYSEQ_PREFIX + key, KEYSEQ_TTL)
                pipe.exists(KEYS_PREFIX + key)
            # results: [seq, key0 incr, key0 expire, key0 exists, key1 ...]
            watched = [key for key, has in zip(keys, pipe.execute()[3::3]) if has]
        if not watched:
            return

        with r.pipeline() as pipe:
            for key in watched:
                pipe.smembers(KEYS_PREFIX + key)
            members = pipe.execute()

        subscriptions: dict[str, list[str]] = {}
        for key, clients in zip(watched, members):
            for client in clients:
                subscriptions.setdefault(client, []).append(key)
        if not subscriptions:
            return

        with r.pipeline() as pipe:
            for client in subscriptions:
                pipe.exists(_watch_key(client))
            alive = pipe.execute()

        # Serialise the envelope once; per-key payloads differ only in the
        # leading key field, so splice instead of re-dumping per client.
        envelope_body = json.dumps(envelope, default=str)[1:]  # strip "{"
        payload_by_key: dict[str, str] = {}

        def payload(key: str) -> str:
            if key not in payload_by_key:
                payload_by_key[key] = '{"key": ' + json.dumps(key) + ", " + envelope_body
            return payload_by_key[key]

        with r.pipeline() as pipe:
            for (client, client_keys), is_alive in zip(subscriptions.items(), alive):
                if not is_alive:
                    for key in client_keys:
                        pipe.srem(KEYS_PREFIX + key, client)
                    continue
                for key in client_keys:
                    pipe.publish(CLIENT_PREFIX + client, payload(key))
            pipe.execute()
    except Exception:  # pylint: disable=broad-exception-caught
        # A redis hiccup must never fail a database write.
        log.exception("Failed to publish observable event")


# ---------------------------------------------------------------------------
# model mixin
# ---------------------------------------------------------------------------

def _previous_state(instance: Any) -> dict[str, Any]:
    """Changed fields and their values before the pending write.

    Only entries in this dict are transitions; ``observable_keys`` falls back
    to the current value for everything else, so no field list is needed here.
    """
    getter = getattr(instance, "get_dirty_fields", None)
    if getter is None:
        return {}
    try:
        dirty = getter(check_relationship=True)
    except Exception:  # pylint: disable=broad-exception-caught
        return {}
    return {name: _norm(value) for name, value in dirty.items()}


def _state_of(instance: Any, field_names) -> dict[str, Any]:
    """Snapshot only the fields named in an ``atomic_update`` call."""
    state: dict[str, Any] = {}
    for name in field_names:
        try:
            field = instance._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        state[field.attname] = _norm(getattr(instance, field.attname))
    return state


class ObservableMixin:
    """Publish explicit keys whenever a row is created, changed or deleted."""

    # pylint: disable-next=unused-argument

    def observable_keys(self, previous: dict[str, Any] | None = None) -> list[str]:
        """Keys this row invalidates.  Default: the row itself.

        Override per model; see ``runtime.observable_keys`` for the grammar and
        the ``values_for``/``id_values`` helpers for transitions.
        """
        from runtime.observable_keys import row_key

        return [row_key(self, self.pk)]

    def notify_observers(
        self,
        action: str = "update",
        previous: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        if _SUPPRESS_EVENTS.get():
            return
        from runtime.observable_keys import observable_keys  # keep imports flat

        # Catalog writes also bust the routing/composer snapshot version
        # (see runtime.routing.catalog_snapshot).  Best-effort: the
        # snapshot TTL is the backstop, so a failure here is not fatal.
        try:
            from runtime.routing.catalog_snapshot import catalog_change

            catalog_change(self, action, previous)
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        publish_model_event(observable_keys(self, previous), self, action, data=data)

    def publish(self, action: str = "update", data: dict[str, Any] | None = None) -> None:
        """Compatibility shim for ``Model.publish("update", data=...)`` call sites."""
        self.notify_observers(action, data=data)

    def save(self, *args: Any, publish: bool = True, **kwargs: Any) -> Any:
        is_new = self._state.adding or self.pk is None
        previous = {} if is_new else _previous_state(self)
        result = super().save(*args, **kwargs)
        if publish:
            try:
                self.notify_observers("create" if is_new else "update", previous=previous)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Failed to notify observers for %s", type(self).__name__)
        return result

    def delete(self, *args: Any, publish: bool = True, **kwargs: Any) -> Any:
        pk = self.pk
        result = super().delete(*args, **kwargs)
        if publish and pk is not None:
            self.pk = pk
            try:
                self.notify_observers("delete")
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Failed to publish delete for %s", type(self).__name__)
            finally:
                self.pk = None
        return result

    def atomic_update(
        self,
        action: str = "update",
        expect: dict[str, Any] | None = None,
        publish: bool = True,
        **fields: Any,
    ) -> int:
        """Perform an atomic update and publish when the row was updated."""
        if (
            "updated_at" not in fields
            and any(field.name == "updated_at" for field in self._meta.fields)
        ):
            fields["updated_at"] = timezone.now()
        previous = _state_of(self, fields) if publish else {}
        updated = type(self).objects.filter(pk=self.pk, **(expect or {})).update(**fields)
        if updated:
            for name, value in fields.items():
                try:
                    setattr(self, name, value)
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
            if publish:
                try:
                    self.notify_observers(action, previous=previous)
                except Exception:  # pylint: disable=broad-exception-caught
                    log.exception("Failed to notify observers for %s", type(self).__name__)
        return updated

    @classmethod
    def atomic_update_by_pk(
        cls,
        pk: Any,
        action: str = "update",
        expect: dict[str, Any] | None = None,
        publish: bool = True,
        **fields: Any,
    ) -> int:
        """Perform an atomic update by primary key."""
        if (
            "updated_at" not in fields
            and any(field.name == "updated_at" for field in cls._meta.fields)
        ):
            fields["updated_at"] = timezone.now()

        previous: dict[str, Any] = {}
        if publish:
            attnames = []
            for name in fields:
                try:
                    attnames.append(cls._meta.get_field(name).attname)
                except FieldDoesNotExist:
                    continue
            if attnames:
                previous = cls.objects.filter(pk=pk).values(*attnames).first() or {}

        updated = cls.objects.filter(pk=pk, **(expect or {})).update(**fields)
        if updated and publish:
            cls.publish_by_pk(pk, action, previous=previous)
        return updated

    @classmethod
    def publish_by_pk(
        cls,
        pk: Any,
        action: str = "update",
        data: dict[str, Any] | None = None,
        previous: dict[str, Any] | None = None,
    ) -> None:
        """Publish an event for a row touched by ``QuerySet.update()``."""
        if pk is None:
            return
        try:
            row = cls.objects.get(pk=pk)
        except cls.DoesNotExist:
            return
        try:
            row.notify_observers(action, previous=previous, data=data)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("Failed to publish %s pk=%s", cls.__name__, pk)
