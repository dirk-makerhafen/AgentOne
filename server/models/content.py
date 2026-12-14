"""Generic content model with deduplication by SHA-256 hash and expiry support."""
from __future__ import annotations

import base64
import json
import threading
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from cachetools import TTLCache

from django.db import models
from django_enum import EnumField
from jinja2 import BaseLoader
from jinja2.sandbox import SandboxedEnvironment

from server.models.observables import ObservableMixin


def _template_finalize(value: Any) -> str:
    """Render a ``{{ ... }}`` interpolation the workflow way.

    Mirrors ``runtime.workflows.types.stringify`` (the finalize used for
    ``task.md`` prompt/agent bodies): ``None`` → ``""``, bools lowercase,
    lists/dicts → JSON.  Kept here so every ``TEMPLATE`` message part renders
    its interpolations identically wherever it is rendered (LLM payload,
    chat/history rendering).
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


# Shared environment for ``TEMPLATE`` message parts.  Sandboxed like the
# workflow body environment, but deliberately *not* ``StrictUndefined``:
# system prompts are stored as ``TEMPLATE`` parts with empty data, and a
# leftover ``{{ ... }}`` in prose must render empty, not fail the turn.
_TEMPLATE_ENV = SandboxedEnvironment(loader=BaseLoader(), finalize=_template_finalize)


def render_template_string(template: str, context: Any) -> str:
    """Render a ``TEMPLATE`` part's content with its template data."""
    return _TEMPLATE_ENV.from_string(template).render(**(context or {}))


# Context-budget estimate for a single image part.  Providers bill per image
# (OpenAI: base 85 tokens + 170 per 512px tile at ``high`` detail), NOT per
# base64 character — so counting the raw data-URI string like text would
# massively over-estimate (a 2048px JPEG would look like ~700k tokens).
# 1500 approximates a 2048px long-edge image at ``auto``/``high`` detail.
IMAGE_TOKEN_ESTIMATE = 1500


# Strings at or above this length are stored content-addressed (one
# GenericContent row, referenced as {"_type": "GenericContent", "pk": ...})
# instead of inline in AgentTaskCall/AgentTaskRun JSON columns.  Keeps
# result_json / carguments_json / arguments_json small when LLM outputs or
# tool payloads carry KBs/MBs of text, and makes content trackable.
GENERIC_CONTENT_DEDUP_THRESHOLD = 256


class ContentType(models.TextChoices):
    """Supported content types for :class:`GenericContent`."""

    IMAGE = "IMAGE"
    TEXT = "TEXT"
    JSON = "JSON"


class GenericContent(ObservableMixin, models.Model):
    """Content-addressed storage deduplicated by SHA-256 hash.

    Each piece of content is stored once and referenced by its hash, with an
    optional expiry for automatic cleanup.
    """


    sha256: str = models.CharField(max_length=64, primary_key=True)
    content: str = models.TextField()
    content_type: ContentType = EnumField(ContentType, default=ContentType.TEXT)
    expires_at: datetime | None = models.DateTimeField(null=True, default=None, blank=True)

    def get(self) -> Any:
        """Return the deserialised content.

        JSON content is parsed via ``json.loads``; all other types return the
        raw string.
        """
        if self.content_type == ContentType.JSON:
            return json.loads(self.content)
        return self.content

    @classmethod
    def from_text(cls, text: str, max_age: int | None = None) -> GenericContent:
        """Create or retrieve a :class:`GenericContent` from a text string.

        Parameters
        ----------
        text:
            The text content to store.
        max_age:
            Optional maximum age in days before the content expires.
        """
        h = sha256(text.encode()).hexdigest()
        item, created = cls.objects.get_or_create(
            sha256=h,
            defaults={"content": text, "content_type": ContentType.TEXT},
        )
        if created:
            _prefill_generic_content_cache(item)
        item.extend_expired_at(max_age=max_age)
        return item

    @classmethod
    def from_image(cls, image_data: str, max_age: int | None = None) -> GenericContent:
        """Create or retrieve a :class:`GenericContent` from image data.

        Parameters
        ----------
        image_data:
            The raw image data string.
        max_age:
            Optional maximum age in days before the content expires.
        """
        h = sha256(image_data.encode()).hexdigest()
        item, created = cls.objects.get_or_create(
            sha256=h,
            defaults={"content": image_data, "content_type": ContentType.IMAGE},
        )
        if created:
            _prefill_generic_content_cache(item)
        item.extend_expired_at(max_age=max_age)
        return item

    @classmethod
    def from_data(
        cls, data: dict[str, Any] | list[Any], max_age: int | None = None
    ) -> GenericContent:
        """Create or retrieve a :class:`GenericContent` from a JSON-serialisable
        Python object.

        Parameters
        ----------
        data:
            The data to serialise (dict or list).
        max_age:
            Optional maximum age in days before the content expires.
        """
        data_str = json.dumps(data, sort_keys=True)
        h = sha256(data_str.encode()).hexdigest()
        item, created = cls.objects.get_or_create(
            sha256=h,
            defaults={"content": data_str, "content_type": ContentType.JSON},
        )
        if created:
            _prefill_generic_content_cache(item)
        item.extend_expired_at(max_age=max_age)
        return item

    @classmethod
    def from_file(cls, path: str, max_age: int | None = None) -> GenericContent:
        """Read a file and store its content deduplicated.

        The content type is guessed from the file extension.

        Image files are read as binary and stored as base64 data URIs so they
        can flow straight into ``image_url`` content blocks; everything else
        is read as text.

        Parameters
        ----------
        path:
            Filesystem path to the file.
        max_age:
            Optional maximum age in days before expiry.
        """
        path = str(path)
        low = path.lower()
        image_exts = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif")
        if low.endswith(image_exts):
            with open(path, "rb") as fh:
                raw = fh.read()
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".bmp": "image/bmp",
                ".tiff": "image/tiff",
                ".tif": "image/tiff",
            }[low[low.rfind("."):]]
            content = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
            content_type = ContentType.IMAGE
        else:
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            content_type = ContentType.TEXT
        h = sha256(content.encode()).hexdigest()
        item, created = cls.objects.get_or_create(
            sha256=h,
            defaults={"content": content, "content_type": content_type},
        )
        if created:
            _prefill_generic_content_cache(item)
        item.extend_expired_at(max_age=max_age)
        return item

    def extend_expired_at(self, max_age: int | None) -> None:
        """Extend the expiry timestamp if ``max_age`` is provided and the
        current expiry is earlier than the proposed new expiry."""
        if not max_age:
            return
        new_expiry = datetime.now() + timedelta(days=max_age)
        self.atomic_update(expect={"expires_at__lt": new_expiry}, expires_at=new_expiry)


# ---------------------------------------------------------------------------
# Content cache: in-process TTLCache in front of the shared Django cache
# (Redis in production).  ``GenericContent`` rows are content-addressed by
# SHA-256, so ``(content_type, content)`` for a given pk can never change;
# ``expires_at`` is deliberately not cached (it moves via
# ``extend_expired_at`` and is irrelevant to reads).  Both layers fail open
# to the DB.  The in-process layer only serves the worker that populated it
# (each of the ~32 Celery prefork workers has its own); the shared layer is
# what makes prefill-on-create and populate-on-read pay off across workers.
# Raw ``(content_type, content)`` pairs are cached, not deserialised values,
# so JSON callers always get a fresh object they may mutate.
# ---------------------------------------------------------------------------

GENERIC_CONTENT_CACHE_TTL_SECONDS = 3600
_GENERIC_CONTENT_MEMORY_MAXSIZE = 256
#: Entries larger than this only go to the shared cache, not the in-process
#: one (a 256-entry cache of multi-MB image payloads would dwarf the DB).
_GENERIC_CONTENT_MEMORY_MAX_VALUE_CHARS = 64 * 1024

_generic_content_memory_cache: TTLCache = TTLCache(
    maxsize=_GENERIC_CONTENT_MEMORY_MAXSIZE, ttl=GENERIC_CONTENT_CACHE_TTL_SECONDS
)
_generic_content_memory_lock = threading.Lock()
_GENERIC_CONTENT_CACHE_MISS = object()


def _generic_content_cache_key(pk: str) -> str:
    return f"agentone:genericcontent:{pk}"


def _content_type_value(content_type: Any) -> str:
    return str(getattr(content_type, "value", content_type))


def _deserialize_generic_content(content_type: Any, raw: str) -> Any:
    if _content_type_value(content_type) == ContentType.JSON.value:
        return json.loads(raw)
    return raw


def _generic_content_memory_put(pk: str, value: tuple[str, str]) -> None:
    if len(value[1]) > _GENERIC_CONTENT_MEMORY_MAX_VALUE_CHARS:
        return
    with _generic_content_memory_lock:
        _generic_content_memory_cache[pk] = value


def _cache_generic_content(pk: str, content_type: Any, raw: str) -> None:
    """Populate both cache layers for *pk*.  Fail-open: never raises."""
    value = (_content_type_value(content_type), raw)
    _generic_content_memory_put(pk, value)
    try:
        from django.core.cache import cache

        cache.set(
            _generic_content_cache_key(pk), value, timeout=GENERIC_CONTENT_CACHE_TTL_SECONDS
        )
    except Exception:  # pylint: disable=broad-exception-caught
        pass


def _prefill_generic_content_cache(item: "GenericContent") -> None:
    """Cache a newly created row — created content is usually read soon."""
    _cache_generic_content(item.pk, item.content_type, item.content)


def _fetch_generic_content_raw(pks: Any) -> dict[str, tuple[str, str]]:
    """Return ``{pk: (content_type, raw_content)}`` for the pks that exist.

    Lookup order: in-process cache, shared cache (one ``get_many``), then a
    single bulk DB query for whatever remains; DB hits populate both cache
    layers.  Fail-open: cache errors are swallowed, and a DB error returns
    whatever was already found (missing pks stay missing).
    """
    wanted = list(dict.fromkeys(pks))
    found: dict[str, tuple[str, str]] = {}
    missing: list[str] = []

    with _generic_content_memory_lock:
        for pk in wanted:
            hit = _generic_content_memory_cache.get(pk, _GENERIC_CONTENT_CACHE_MISS)
            if hit is _GENERIC_CONTENT_CACHE_MISS:
                missing.append(pk)
            else:
                found[pk] = hit

    if missing:
        try:
            from django.core.cache import cache

            shared = cache.get_many([_generic_content_cache_key(pk) for pk in missing])
        except Exception:  # pylint: disable=broad-exception-caught
            shared = {}
        still_missing = []
        for pk in missing:
            value = shared.get(_generic_content_cache_key(pk))
            if isinstance(value, (tuple, list)) and len(value) == 2:
                pair = (str(value[0]), str(value[1]))
                found[pk] = pair
                _generic_content_memory_put(pk, pair)
            else:
                still_missing.append(pk)
        missing = still_missing

    if missing:
        try:
            rows = GenericContent.objects.filter(pk__in=missing).values_list(
                "pk", "content_type", "content"
            )
            for pk, content_type, raw in rows:
                pair = (_content_type_value(content_type), raw)
                found[pk] = pair
                _cache_generic_content(pk, content_type, raw)
        except Exception:  # pylint: disable=broad-exception-caught
            pass
    return found


def pack_large_string(text: str) -> Any:
    """Return *text* inline or as a GenericContent ref dict.

    Fail-open: if the DB write fails (migrations, no DB), the raw string
    is returned so serialization never breaks.
    """
    if len(text) < GENERIC_CONTENT_DEDUP_THRESHOLD:
        return text
    try:
        item = GenericContent.from_text(text)
        return {"_type": "GenericContent", "pk": item.pk}
    except Exception:
        return text


def unpack_generic_content(instance: Any) -> Any:
    """Return the plain value for a GenericContent instance, else passthrough."""
    if isinstance(instance, GenericContent):
        try:
            return instance.get()
        except Exception:
            return None
    return instance


def _is_generic_content_ref(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and set(obj.keys()) == {"_type", "pk"}
        and obj.get("_type") == "GenericContent"
    )


def resolve_generic_content_refs(obj: Any) -> Any:
    """Recursively unwrap ``{"_type": "GenericContent", "pk": ...}`` refs.

    Used when rendering stored JSON (e.g. ``AgentTaskCall.carguments_json``)
    back to plain values for the LLM.  All refs are collected first and
    fetched in bulk (in-process cache → shared cache → one DB query), so a
    cold payload costs one query regardless of ref count.  Fail-open: refs
    that cannot be loaded (missing row, DB/cache error, corrupt JSON) keep
    their original ref dict so rendering never breaks.
    """
    pks: list[Any] = []

    def collect(node: Any) -> None:
        if _is_generic_content_ref(node):
            pks.append(node["pk"])
        elif isinstance(node, dict):
            for value in node.values():
                collect(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                collect(value)

    collect(obj)
    raw_by_pk: dict[Any, tuple[str, str]] = {}
    if pks:
        try:
            raw_by_pk = _fetch_generic_content_raw(pks)
        except Exception:  # pylint: disable=broad-exception-caught
            raw_by_pk = {}

    def rebuild(node: Any) -> Any:
        if _is_generic_content_ref(node):
            pair = raw_by_pk.get(node["pk"])
            if pair is None:
                return node
            try:
                return _deserialize_generic_content(pair[0], pair[1])
            except Exception:  # pylint: disable=broad-exception-caught
                return node
        if isinstance(node, dict):
            return {k: rebuild(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            resolved = [rebuild(v) for v in node]
            return type(node)(resolved) if isinstance(node, tuple) else resolved
        return node

    return rebuild(obj)
