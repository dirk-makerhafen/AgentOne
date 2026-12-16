"""Cached provider/model catalog payload shared by routing and the picker.

Both hot paths used to rebuild the full catalog from the database on every
invocation: ``build_chain`` joined every enabled offering to its provider
and model (keys prefetched) per LLM attempt, and the composer picker scanned
the selectable catalog twice per render.  This module builds that catalog
once, stores it as a plain-dict payload in the shared (Redis) Django cache
with a short TTL, and reconstructs real model instances from it on each
read, so downstream code keeps working with :class:`AiModelOffering` /
:class:`ApiProvider` / :class:`AiModel` / :class:`ApiKey` objects.

Staleness contract:

* The payload carries the *configuration* facts: enabled flags, offering
  free/cloud/limits, provider identity and limits, model facts, key
  enabled/budget, and observed-health status (with ``status_retry_at``
  restored as a datetime, so ``health_blocks_calls()`` still expires
  correctly).  It is rebuilt at most every :data:`CATALOG_TTL_SECONDS`.
* The version counter is bumped on observable writes to the four catalog
  models when a snapshot-relevant field changed (see
  :func:`catalog_change`, hooked from
  ``server.models.observables.ObservableMixin.notify_observers``), which
  makes the next read rebuild immediately in the common autocommit case.
  Writes that bypass the observable mixin (raw ``QuerySet.update()``,
  ``bulk_create``) are covered by the TTL alone.
* Genuinely volatile data stays live: reconstructed instances are real
  model objects, so ``active_call_count()``, ``requests_last_minute()``,
  ``is_rate_limited()`` and friends still query the database.  Key
  cooldowns are likewise re-checked live by the rate limiter (which reads
  keys through fresh querysets, not this snapshot).
* Secrets are not cached: ``ApiKey.key`` is stripped from the payload
  (routing only needs enabled/budget; the rate limiter fetches fresh keys
  with their secrets).  ``ApiProvider.default_api_key`` is kept because
  keyless providers actually call with it.
* A few large display-only text fields are excluded (provider/manifest
  instructions, model descriptions, offering conditions); none of the
  snapshot consumers read them — UI pages that do use their own querysets.

Every cache failure fails open to a direct database build.
"""
# pylint: disable=import-outside-toplevel,protected-access,global-statement,invalid-name
# (lazy model imports avoid app-loading cycles; protected members are the
#  Django prefetch/result-cache plumbing reconstruction relies on.)
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any

from django.db import transaction

log = logging.getLogger(__name__)

#: How long a built payload may be served from the shared cache.
CATALOG_TTL_SECONDS = 45
#: How long a process may reuse its in-process payload copy.  The shared
#: version counter is still consulted on every read, so a bump elsewhere
#: is honoured immediately; this only skips re-fetching the (large)
#: payload itself from Redis.
LOCAL_TTL_SECONDS = 5

VERSION_KEY = "agentone:catalog:version"
_SNAPSHOT_KEY_PREFIX = "agentone:catalog:snapshot:"

#: Model class name -> fields never written into the payload.
_EXCLUDED_FIELDS: dict[str, frozenset[str]] = {
    "ApiProvider": frozenset(
        {"description", "setup_instructions", "free_setup_instructions"}
    ),
    "AiModel": frozenset({"description"}),
    "AiModelOffering": frozenset({"conditions"}),
    "ApiKey": frozenset({"key"}),
}

#: Model class name -> fields whose change does *not* need a rebuild
#: (volatile counters/cooldowns stay live via the model methods).
_VOLATILE_FIELDS: dict[str, frozenset[str]] = {
    "AiModelOffering": frozenset({"last_usage"}),
    "ApiProvider": frozenset({"last_usage"}),
    "AiModel": frozenset(),
    # Keys: routing/composer only read enabled/budget.  Cooldown writes
    # happen on every 429 and must not bust the snapshot each time; the
    # rate limiter re-checks them live on fresh key rows.
    "ApiKey": frozenset(
        {
            "key",
            "rate_limit_until",
            "rate_limit_hits",
            "comment",
            "status",
            "status_reason",
            "status_detail",
            "status_changed_at",
            "status_retry_at",
            "consecutive_failures",
        }
    ),
}

CATALOG_MODEL_NAMES = frozenset(_EXCLUDED_FIELDS)

_local_lock = threading.Lock()
_local_version: int | None = None
_local_payload: dict[str, Any] | None = None
_local_at = 0.0


# ---------------------------------------------------------------------------
# version counter / invalidation
# ---------------------------------------------------------------------------

def _cache():
    from django.core.cache import cache

    return cache


def bump_catalog_version() -> None:
    """Advance the shared catalog version.  Fail-open: never raises."""
    try:
        cache = _cache()
        try:
            cache.incr(VERSION_KEY)
        except ValueError:
            cache.set(VERSION_KEY, 1, timeout=None)
    except Exception:  # pylint: disable=broad-exception-caught
        pass


def _current_version() -> int | None:
    """Shared version counter, or ``None`` when the cache is unavailable."""
    try:
        return int(_cache().get(VERSION_KEY) or 0)
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def catalog_change(instance: Any, action: str, previous: dict[str, Any] | None) -> None:
    """Bump the catalog version when *instance* changed snapshot-relevant state.

    Called from ``ObservableMixin.notify_observers`` after every save,
    delete and atomic update.  The bump is immediate (so transactional
    callers such as tests see it) and repeated on commit when inside an
    explicit transaction (so a pre-commit rebuild cannot pin stale rows
    under the new version for the whole TTL).
    """
    name = type(instance).__name__
    if name not in CATALOG_MODEL_NAMES:
        return
    if action in ("create", "delete") or not previous:
        relevant = True
    else:
        changed = {
            key[:-3] if key.endswith("_id") else key for key in previous
        }
        irrelevant = (
            _VOLATILE_FIELDS.get(name, frozenset())
            | _EXCLUDED_FIELDS.get(name, frozenset())
            | {"created_at", "updated_at"}
        )
        relevant = bool(changed - irrelevant)
    if not relevant:
        return
    bump_catalog_version()
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(bump_catalog_version)


# ---------------------------------------------------------------------------
# payload build (from the database)
# ---------------------------------------------------------------------------

def _serialize(instance: Any) -> dict[str, Any]:
    excluded = _EXCLUDED_FIELDS.get(type(instance).__name__, frozenset())
    data: dict[str, Any] = {}
    for field in instance._meta.concrete_fields:
        if field.name in excluded:
            continue
        value = field.value_from_object(instance)
        if isinstance(value, (datetime, date)):
            value = value.isoformat()
        data[field.attname] = value
    return data


def _build_payload() -> dict[str, Any]:
    from server.models.providers.ai_model_offering import AiModelOffering

    offerings = (
        AiModelOffering.objects.filter(enabled=True)
        .select_related("api_provider", "model")
        .prefetch_related("api_provider__api_keys")
        .order_by("model__name", "api_provider__name", "pk")
    )
    providers: dict[int, dict[str, Any]] = {}
    models: dict[int, dict[str, Any]] = {}
    keys_by_provider: dict[int, list[dict[str, Any]]] = {}
    rows: list[dict[str, Any]] = []
    for offering in offerings:
        provider = offering.api_provider
        if provider.pk not in providers:
            providers[provider.pk] = _serialize(provider)
            keys = sorted(provider.api_keys.all(), key=lambda k: k.pk or 0)
            keys_by_provider[provider.pk] = [_serialize(k) for k in keys]
        if offering.model_id not in models:
            models[offering.model_id] = _serialize(offering.model)
        rows.append(_serialize(offering))
    return {
        "providers": providers,
        "models": models,
        "keys": keys_by_provider,
        "offerings": rows,
    }


def _get_payload() -> dict[str, Any]:
    global _local_version, _local_payload, _local_at

    version = _current_version()
    now = time.monotonic()
    if version is not None:
        with _local_lock:
            if (
                _local_payload is not None
                and _local_version == version
                and now - _local_at < LOCAL_TTL_SECONDS
            ):
                return _local_payload
        try:
            payload = _cache().get(_SNAPSHOT_KEY_PREFIX + str(version))
        except Exception:  # pylint: disable=broad-exception-caught
            payload = None
        if isinstance(payload, dict) and "offerings" in payload:
            with _local_lock:
                _local_version, _local_payload, _local_at = version, payload, now
            return payload

    payload = _build_payload()
    if version is not None:
        # Only publish under the version we read if nobody bumped while we
        # were building; otherwise the next read rebuilds under the new one.
        if _current_version() == version:
            try:
                _cache().set(
                    _SNAPSHOT_KEY_PREFIX + str(version),
                    payload,
                    timeout=CATALOG_TTL_SECONDS,
                )
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        with _local_lock:
            _local_version, _local_payload, _local_at = version, payload, now
    return payload


# ---------------------------------------------------------------------------
# reconstruction
# ---------------------------------------------------------------------------

_dirtyfields_connected: set[type] = set()
_reconstruct_lock = threading.Lock()


def _copy_mutable(value: Any) -> Any:
    """Deepcopy container values only; scalars/dates/strings are immutable."""
    if isinstance(value, (dict, list, set)):
        from copy import deepcopy

        return deepcopy(value)
    return value


def _reconstruct(cls: Any, data: dict[str, Any]) -> Any:
    """Build a model instance from payload data without ``cls()`` overhead.

    ``cls()`` runs Models.__init__ plus DirtyFieldsMixin.__init__, which
    deep-copies every field value into ``_original_state`` and re-connects
    the ``post_save`` sweeper signal — measured ~0.5 s per 10k instances,
    dominated by deepcopy of immutable scalars and per-instance signal
    connects. This replicates exactly the state those establish:

    * fields set from payload (``to_python``-converted like before), with
      ``Model.__init__`` defaults for payload-excluded fields;
    * ``_original_state`` snapshot with the same values, deep-copying only
      mutable containers (so in-place edits are dirty-detectable and cannot
      corrupt the shared cached payload);
    * ``post_save`` sweeper connected once per class;
    * ``_legacy`` dict for AiModelOffering's custom ``__init__`` contract.

    ``_state.adding`` is False, matching instances loaded from the DB.
    """
    from django.core.files import File
    from django.db.models import DateField, DateTimeField
    from django.db.models.base import ModelState

    instance = object.__new__(cls)
    instance._state = ModelState()
    instance._state.adding = False
    if hasattr(cls, "_LEGACY_MODEL_FIELDS"):
        instance._legacy = {}

    original: dict[str, Any] = {}
    for field in cls._meta.concrete_fields:
        if field.attname in data:
            value = data[field.attname]
            if isinstance(value, str) and isinstance(field, (DateField, DateTimeField)):
                value = field.to_python(value)
            elif value is not None and not field.is_relation:
                try:
                    value = field.to_python(value)
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
        else:
            # Mirror Model.__init__: every concrete field is set, falling
            # back to get_default() ("" for string fields — this is what
            # keeps payload-excluded fields like ApiKey.key empty instead
            # of deferred-to-DB).
            value = field.get_default()
        setattr(instance, field.attname, _copy_mutable(value))
        if isinstance(value, File):
            # Mirrors dirtyfields._as_dict (stores the file name).
            original[field.name] = value.name
        else:
            original[field.name] = _copy_mutable(value)
    instance._original_state = original

    with _reconstruct_lock:
        if cls not in _dirtyfields_connected:
            from dirtyfields.dirtyfields import reset_state
            from django.db.models.signals import post_save

            post_save.connect(
                reset_state,
                sender=cls,
                weak=False,
                dispatch_uid=f"{cls.__name__}-DirtyFieldsMixin-sweeper",
            )
            _dirtyfields_connected.add(cls)
    return instance


def catalog_offerings() -> list[Any]:  # pylint: disable=too-many-locals
    """Enabled offerings (any provider state) as fresh model instances.

    Ordered by model name then provider name, matching the catalog
    querysets this replaces.  Each call reconstructs new instances (with
    new provider/model/key objects), so callers may mutate or save them
    without affecting other readers.  ``api_keys`` is prefetched from the
    payload: ``.all()`` answers from the snapshot, while ``.filter()``
    still hits the database and returns rows with their real secrets.
    """
    from server.models.providers.ai_model import AiModel
    from server.models.providers.ai_model_offering import AiModelOffering
    from server.models.providers.api_key import ApiKey
    from server.models.providers.api_provider import ApiProvider

    payload = _get_payload()
    providers: dict[int, Any] = {}
    for pk, data in payload["providers"].items():
        provider = _reconstruct(ApiProvider, data)
        keys = [_reconstruct(ApiKey, k) for k in payload["keys"].get(pk, [])]
        for key in keys:
            key._state.fields_cache["api_provider"] = provider
        # Mirror what prefetch_related stores: a queryset whose result
        # cache is already populated.  A plain list breaks manager methods
        # (``.filter()`` goes back to the database, as it should).
        key_qs = ApiKey.objects.filter(pk__in=[k.pk for k in keys])
        key_qs._result_cache = keys
        key_qs._prefetch_done = True
        provider._prefetched_objects_cache = {"api_keys": key_qs}
        providers[pk] = provider
    models = {
        pk: _reconstruct(AiModel, data) for pk, data in payload["models"].items()
    }

    offerings = []
    for data in payload["offerings"]:
        offering = _reconstruct(AiModelOffering, data)
        provider = providers.get(data["api_provider_id"])
        model = models.get(data["model_id"])
        if provider is not None:
            offering._state.fields_cache["api_provider"] = provider
        if model is not None:
            offering._state.fields_cache["model"] = model
        offerings.append(offering)
    return offerings
