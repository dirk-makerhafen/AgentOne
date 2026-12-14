"""Independently cacheable htmx components.

Every visible element with a server-derived state is a component with its own
URL, its own ETag and its own observable keys.  A page shell contains
placeholders; the browser loads each placeholder once and then revalidates it
only when one of its keys fires.

Two render modes
----------------

``render=full`` (default)
    Render the component *and* its children inline.  Used for direct document
    loads and for clients without JavaScript.  The response is a real tree.

``render=htmx``
    Render the component with placeholders for its children.  Used by every
    htmx request.  A parent swap therefore never destroys a child that is
    already loaded: component wrappers carry ``hx-preserve`` and htmx moves the
    live element into the new fragment by id.

    Container builders may set ``inline_children=True`` in their context to
    render children inline even for ``render=htmx`` responses.  Use this for
    list/thread containers that would otherwise fan out many placeholder loads
    on a full container refetch (e.g. SSE reset/reconnect).

Cache policy
------------

* Live components (they have observable keys) are ``private, no-cache`` with
  an ETag.  ``app.js`` sends ``If-None-Match`` together with
  ``X-AgentOne-ETag: 1``; an unchanged component answers ``204`` so htmx skips
  the swap and the browser keeps focus and open ``<details>``.  A browser's own
  cache revalidation has no marker and always gets a full ``200`` body — a lazy
  fragment must never answer ``204`` on its first load and stay empty.
* Immutable components (finished messages, terminal responses) are
  ``private, max-age=31536000, immutable`` and carry no SSE trigger.

ETag-before-render
------------------

A conditional revalidation must not pay for a build it may discard.  Every
render therefore records a short-lived server-side cache entry — ETag, the
observable keys the render read, their publish sequences and, for *scoped*
keys (``Model:<pk>``, ``Model.<fk>:<id>``), a cheap digest of
``(count, max pk, max updated_at)`` over the key's rows.  No body is cached:
a cached body could embed one request's CSRF token, so only the metadata
needed to answer ``204`` is kept.  On revalidation the entry is fresh when
no key published an advance the digest cannot explain away (an unrelated
row on the same relation key leaves the digest unchanged and still answers
``204`` — now without running ``build()`` or the template at all).  Any
Redis/digest failure fails open to the previous render-then-compare path.

Write contract: publish sequences only advance for writes that go through
the observable publish path (``save()`` / ``atomic_update*()`` /
``publish_by_pk()``), exactly like SSE delivery itself, and the digest
relies on ``updated_at`` being bumped by those writes.  A raw
``QuerySet.update()`` that bypasses both was already invisible to live tabs.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlencode

from cachetools import TTLCache

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.db.models import BooleanField, Count, DateTimeField, IntegerField, Max
from django.http import Http404, HttpResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone as dj_timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_GET

from runtime.observable_queries.observer import registered_keys, subscribe
from server.models.observables import key_seqs, publish_sequence

__all__ = [
    "ComponentData",
    "HX_DISINHERIT",
    "component_url",
    "render_component",
    "render_component_ref",
    "render_fragment",
    "section_sidebar",
]


#: Attributes htmx inherits from an ancestor when the element itself does not
#: define them.  A component wrapper owns ``hx-swap``/``hx-sync`` for its *own*
#: request; without ``hx-disinherit`` every link and form inside the wrapper
#: also inherits them.  That is how a boosted child link ended up sharing the
#: wrapper's ``hx-sync`` and being aborted by the wrapper's SSE refetch, and
#: how a nested form could swap into the wrapper's target.
#:
#: ``hx-boost`` is deliberately absent: links inside components must keep
#: inheriting boost from ``<body>``.  Never use ``hx-disinherit="*"`` for the
#: same reason.
INHERITED_ATTRIBUTES = (
    "hx-confirm",
    "hx-encoding",
    "hx-params",
    "hx-prompt",
    "hx-push-url",
    "hx-replace-url",
    "hx-select",
    "hx-select-oob",
    "hx-swap",
    "hx-sync",
    "hx-target",
)

HX_DISINHERIT = " ".join(INHERITED_ATTRIBUTES)


@dataclass
class ComponentData:
    """Everything one component render needs from the domain layer."""

    context: dict[str, Any]
    keys: tuple[str, ...] = ()
    immutable: bool = False
    # When True, the component also refetches on SSE reconnect/reset. Disable for
    # leaf items that are fully rebuilt by a parent container's reset.
    reset: bool = True


@dataclass
class ComponentSpec:
    name: str
    template: str
    build: Callable[[Any, int | None, dict[str, Any]], ComponentData]
    url_name: str | None = None
    title: str = ""


_REGISTRY: dict[str, ComponentSpec] = {}


def register(spec: ComponentSpec) -> ComponentSpec:
    _REGISTRY[spec.name] = spec
    return spec


def get_spec(name: str) -> ComponentSpec:
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise Http404(f"unknown component {name}") from exc


# ---------------------------------------------------------------------------
# URLs and ids
# ---------------------------------------------------------------------------

#: Params that exist only for one in-process render (a pre-built row handed
#: from a container builder to an inline child builder).  They must never
#: leak into a component URL or id: the URL is fetched later by a fresh
#: request that has no such object.
INTERNAL_PARAMS = frozenset({"_row", "_session"})


def _clean_params(params: dict[str, Any]) -> dict[str, str]:
    return {
        key: str(value)
        for key, value in params.items()
        if value not in (None, "") and key != "render" and key not in INTERNAL_PARAMS
    }


def component_id(name: str, pk: int | None, params: dict[str, Any]) -> str:
    payload = json.dumps(
        {"k": sorted(_clean_params(params).items()), "p": pk},
        separators=(",", ":"),
    )
    digest = hashlib.sha1(payload.encode()).hexdigest()[:8]
    return f"c-{name}-{pk if pk is not None else 0}-{digest}"


def component_url(
    name: str,
    pk: int | None = None,
    params: dict[str, Any] | None = None,
    *,
    htmx: bool = True,
) -> str:
    spec = get_spec(name)
    if spec.url_name:
        base = reverse(f"webui:{spec.url_name}")
    elif pk is None:
        base = reverse("webui:component_root", args=[name])
    else:
        base = reverse("webui:component", args=[name, pk])
    query = _clean_params(params or {})
    if htmx:
        query["render"] = "htmx"
    return f"{base}?{urlencode(query)}" if query else base


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _etag(html: str) -> str:
    """Stable ETag for one rendered component.

    CSRF tokens are masked per request by Django, so two identical renders
    would otherwise never share an ETag and the client would re-render on every
    event.  Masking them is safe: the token is not part of the component state.
    """
    canonical = re.sub(
        r'(name="csrfmiddlewaretoken" value=")[^"]*(")', r"\1\2", html
    )
    return '"' + hashlib.sha256(canonical.encode()).hexdigest()[:32] + '"'


def _is_client_revalidation(request, etag: str) -> bool:
    """Only honour ETags sent by our own htmx client, not browser cache probes.

    Live fragments use ``private, no-cache``, so a browser may revalidate them
    itself on a later page load.  A bare ``204`` would make htmx skip the first
    swap of a lazily loaded fragment (the detail pane would stay "Loading…").
    ``app.js`` marks its conditional GETs with ``X-AgentOne-ETag``; only those
    revalidations may skip the swap.
    """
    return (
        request.headers.get("If-None-Match") == etag
        and request.headers.get("X-AgentOne-ETag") == "1"
    )


# ---------------------------------------------------------------------------
# ETag-before-render cache (metadata only — never a response body)
# ---------------------------------------------------------------------------

#: How long a render's metadata may justify a pre-render ``204``.  The bound
#: also caps how stale time-dependent markup (relative timestamps) can get on
#: a component whose keys never publish.
_ETAG_TTL_SECONDS = 120

#: Upper bound on tracked (component/fragment, identity) renders per process.
_ETAG_CACHE_MAXSIZE = 2048


@dataclass
class _EtagEntry:
    etag: str
    keys: tuple[str, ...]
    seqs: dict[str, int]
    # Digest of the entry's scoped keys, or None when any key is not digestible
    # (then only exact publish-sequence equality counts as fresh).
    digest: tuple | None
    unscoped_keys: tuple[str, ...] = ()
    expires_at: float = field(default_factory=lambda: time.monotonic() + _ETAG_TTL_SECONDS)


_ETAG_CACHE: TTLCache = TTLCache(maxsize=_ETAG_CACHE_MAXSIZE, ttl=_ETAG_TTL_SECONDS)
_ETAG_CACHE_LOCK = threading.Lock()
_MODELS_BY_NAME: dict[str, Any] | None = None


def _request_identity(request) -> tuple[Any, str]:
    """Partition cache entries by viewer and render timezone.

    Entries never hold a body, but a ``204`` asserts *this* request's render
    would be unchanged, so an anonymous entry must not vouch for a logged-in
    one (builders may read ``request.user``) — or across timezones.
    """
    user = getattr(request, "user", None)
    user_pk = getattr(user, "pk", None) if getattr(user, "is_authenticated", False) else None
    return (user_pk, str(dj_timezone.get_current_timezone()))


def _models_by_name() -> dict[str, Any]:
    global _MODELS_BY_NAME
    if _MODELS_BY_NAME is None:
        _MODELS_BY_NAME = {
            model.__name__: model
            for model in apps.get_models()
            if not model._meta.abstract and not model._meta.proxy and not model._meta.auto_created
        }
    return _MODELS_BY_NAME


def _coerce_filter_value(model, field_name: str, raw: str):
    """Coerce one key-encoded filter value to the field's Python type."""
    if field_name == "pk":
        return int(raw)
    try:
        model_field = model._meta.get_field(field_name)
    except FieldDoesNotExist:
        # Attname form (``session_id``) resolves through its field.
        model_field = next(
            (f for f in model._meta.fields if f.attname == field_name), None
        )
        if model_field is None:
            raise
    if isinstance(model_field, BooleanField):
        if raw == "true":
            return True
        if raw == "false":
            return False
        raise ValueError(raw)
    if isinstance(model_field, IntegerField):
        return int(raw)
    if isinstance(model_field, DateTimeField):
        raise ValueError("datetime key filters are not digestible")
    return raw


def _key_scope(key: str, models: dict[str, Any]) -> tuple[Any, list[tuple[str, Any]]] | str | None:
    """Parse one observable key into ``(model, filters)`` for digesting.

    Returns ``(model, filters)`` for scoped keys, ``"unscoped"`` for bare
    model / root keys (a table-wide digest is not worth its scan), and
    ``None`` when the key cannot be resolved to a queryset at all.
    """
    base, _, variant = key.partition("@")
    filters: list[tuple[str, Any]] = []
    left, sep, raw_value = base.partition(":")
    if not sep:
        if "." in left:
            _model_name, _, field_name = left.partition(".")
            if field_name == "root":
                return "unscoped"
            # ``Model.field`` without a value is not a key the grammar emits.
            return None
        return "unscoped"
    if "." in left:
        model_name, _, field_name = left.partition(".")
    else:
        # ``Model:<pk>`` — the row key.
        model_name, field_name = left, "pk"
    model = models.get(model_name)
    if model is None or not field_name:
        return None
    try:
        filters.append((field_name, _coerce_filter_value(model, field_name, raw_value)))
        if variant:
            v_field, _, v_raw = variant.partition(":")
            filters.append((v_field, _coerce_filter_value(model, v_field, v_raw)))
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    return model, filters


def _keys_digest(keys: tuple[str, ...]) -> tuple[tuple | None, tuple[str, ...]]:
    """Cheap version token over ``keys``: one aggregate per scoped key.

    ``(count, max pk, max updated_at)`` changes on insert and delete (count /
    max pk) and on any in-place edit through the publish path (the edited
    row's ``updated_at`` becomes the new maximum).  Returns ``(None, keys)``
    when any scoped key is not digestible, so the caller falls back to
    publish-sequence equality alone.
    """
    models = _models_by_name()
    unscoped: list[str] = []
    parts: list[tuple] = []
    try:
        for key in keys:
            scope = _key_scope(key, models)
            if scope == "unscoped":
                unscoped.append(key)
                continue
            if not isinstance(scope, tuple):
                return None, tuple(keys)
            model, filters = scope
            if not any(f.name == "updated_at" for f in model._meta.fields):  # pylint: disable=no-member
                return None, tuple(keys)
            agg = model.objects.filter(**dict(filters)).aggregate(  # pylint: disable=no-member
                rows=Count("pk"), max_pk=Max("pk"), max_updated=Max("updated_at")
            )
            parts.append((key, agg["rows"], agg["max_pk"], agg["max_updated"]))
    except Exception:  # pylint: disable=broad-exception-caught
        return None, tuple(keys)
    return tuple(parts), tuple(unscoped)


def _entry_fresh(entry: _EtagEntry) -> bool:  # pylint: disable=too-many-return-statements
    """Whether ``entry`` still describes the current state of its keys."""
    if time.monotonic() >= entry.expires_at:
        return False
    current = key_seqs(entry.keys)
    if current is None:
        return False
    if entry.digest is None:
        return current == entry.seqs
    if any(current.get(key) != entry.seqs.get(key) for key in entry.unscoped_keys):
        return False
    digest, _ = _keys_digest(entry.keys)
    if digest is None:
        return current == entry.seqs
    if digest != entry.digest:
        return False
    # The publish that prompted this revalidation left the scoped rows
    # untouched (e.g. another session's row on the same relation key):
    # adopt the new sequences so the next check is digest-only again.
    entry.seqs = current
    return True


def _fresh_entry(cache_key, client_etag: str | None) -> _EtagEntry | None:
    """The cached entry a conditional request may answer ``204`` from."""
    if not client_etag:
        return None
    with _ETAG_CACHE_LOCK:
        entry = _ETAG_CACHE.get(cache_key)
    if entry is None or entry.etag != client_etag:
        return None
    try:
        return entry if _entry_fresh(entry) else None
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _store_entry(cache_key, etag: str, keys: tuple[str, ...], seq_at_start: int | None) -> None:
    """Record render metadata for a future pre-render ``204``.

    The entry is only stored when no publish landed while the component was
    building/rendering (global sequence unchanged and per-key sequences
    stable across the store): a publish inside that window may post-date
    the rows the render actually read, and caching its sequence would
    later vouch for state the HTML never saw.
    """
    keys = tuple(dict.fromkeys(key for key in keys if key))
    if not keys or seq_at_start is None:
        return
    try:
        seqs = key_seqs(keys)
        if seqs is None:
            return
        digest, unscoped = _keys_digest(keys)
        if publish_sequence() != seq_at_start or key_seqs(keys) != seqs:
            return
        entry = _EtagEntry(etag=etag, keys=keys, seqs=seqs, digest=digest, unscoped_keys=unscoped)
        with _ETAG_CACHE_LOCK:
            _ETAG_CACHE[cache_key] = entry
    except Exception:  # pylint: disable=broad-exception-caught
        return


def render_fragment(
    request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    keys: tuple[str, ...] = (),
    status: int = 200,
) -> HttpResponse:
    """Render a small live fragment with the same ETag contract as components.

    Ad-hoc fragments (composer footer, panel body, polling output, kanban board)
    sit inside an element that owns its own ``hx-get``/``hx-trigger``.  They
    cannot use the component wrapper, but they still must not be swapped when
    their HTML did not change: an SSE refresh that replaces a button row on
    every task-call event makes the controls flicker.

    ``app.js`` remembers the ETag of every GET response by request path and
    sends it back as ``If-None-Match`` with ``X-AgentOne-ETag: 1``.  An unchanged
    fragment therefore answers ``204`` and htmx leaves the live DOM (and focus)
    alone; browser-native revalidation still gets the full body.

    ``keys`` are the observable keys of any hand-written ``sse:`` trigger in
    the fragment.  They are registered for the active tab before the response
    is sent, so no client-side watch sync is needed.
    """
    is_get = request.method == "GET"
    seq_at_start = publish_sequence() if is_get else None
    # The caller has already built its context, so this can only skip the
    # template render — but it still answers ``204`` for a fragment whose
    # keys did not move, without re-rendering it.
    cache_key = ("fragment", request.get_full_path(), _request_identity(request)) if is_get else None
    if cache_key is not None and request.headers.get("X-AgentOne-ETag") == "1":
        entry = _fresh_entry(cache_key, request.headers.get("If-None-Match"))
        if entry is not None:
            subscribe(entry.keys)
            response = HttpResponse()
            response["Vary"] = "Cookie, X-AgentOne-ETag"
            response["Cache-Control"] = "private, no-cache"
            response["ETag"] = entry.etag
            response.status_code = 204
            response["Content-Length"] = "0"
            return response

    html = render_to_string(template_name, context or {}, request=request)
    subscribe(keys)
    etag = _etag(html)
    if cache_key is not None:
        _store_entry(
            cache_key,
            etag,
            tuple(dict.fromkeys((*keys, *registered_keys()))),
            seq_at_start,
        )

    response = HttpResponse()
    response["Vary"] = "Cookie, X-AgentOne-ETag"
    response["Cache-Control"] = "private, no-cache"
    response["ETag"] = etag
    if _is_client_revalidation(request, etag):
        response.status_code = 204
        response["Content-Length"] = "0"
        return response

    response.status_code = status
    response.content = html
    response["Content-Length"] = str(len(response.content))
    return response


def _trigger(keys: tuple[str, ...], *, reset: bool = True) -> str:
    if not keys:
        return ""
    parts = [f"sse:{key} delay:150ms" for key in keys]
    if reset:
        parts.append("sse:reset delay:150ms")
    return ", ".join(parts)


def _open_tag(
    name: str,
    pk: int | None,
    params: dict[str, Any],
    *,
    etag: str | None = None,
    keys: tuple[str, ...] = (),
    reset: bool = True,
    placeholder: bool = False,
    preserve: bool = True,
) -> str:
    url = component_url(name, pk, params, htmx=True)
    attrs = [
        f'id="{component_id(name, pk, params)}"',
        'class="c"',
        f'data-component="{escape(name)}"',
        f'hx-get="{escape(url)}"',
        'hx-swap="outerHTML"',
        'hx-sync="this:replace"',
        # htmx checks ``hx-disinherit`` on the element that *owns* the inherited
        # attribute, not on this wrapper.  An ancestor with ``hx-target`` (the
        # tool card's detail pane, a composer form, ...) would otherwise capture
        # this wrapper's SSE refetch and replace that ancestor instead of itself.
        'hx-target="this"',
        f'hx-disinherit="{HX_DISINHERIT}"',
    ]
    if etag and not placeholder:
        attrs.append(f'data-component-etag="{escape(etag)}"')
    # hx-preserve keeps an already-loaded component alive when a parent swap
    # re-renders and emits a placeholder for it (htmx 2 moves the preserved old
    # element into the new fragment by id).  htmx 2's preserve pass would also
    # pantry a self-targeted outerHTML swap when the response carries the same
    # preserved id (placeholder load, SSE/reset refetch), which drops the element
    # or discards the response; webui/static/webui/app.js removes the target id
    # in htmx:beforeSwap to prevent that.  Do not remove that workaround.
    if preserve:
        attrs.append("hx-preserve")
    if placeholder:
        attrs.append('hx-trigger="load, intersect once"')
    else:
        trigger = _trigger(keys, reset=reset)
        if trigger:
            attrs.append(f'hx-trigger="{escape(trigger)}"')
        else:
            # htmx defaults to `click` for an hx-get element with no explicit
            # trigger.  Keyless/immutable wrappers would then refetch on every
            # bubbled click from a child (e.g. a panel tab button), replacing
            # the subtree with stale server state.  Use an event we never send.
            attrs.append('hx-trigger="agentone:none"')
    return "<div " + " ".join(attrs) + ">"


def _wrap(
    name: str,
    pk: int | None,
    params: dict[str, Any],
    inner: str,
    *,
    etag: str | None,
    keys: tuple[str, ...],
    reset: bool = True,
    placeholder: bool = False,
    preserve: bool = True,
) -> str:
    if placeholder and name.endswith("-sidebar"):
        # The boosted shell is asserted to contain the sidebar landmark even
        # before the component request settles.
        inner = '<aside class="sidebar" id="sidebar"></aside>'
    return _open_tag(
        name, pk, params, etag=etag, keys=keys, reset=reset, placeholder=placeholder,
        preserve=preserve,
    ) + inner + "</div>"


def _collect_keys(data: ComponentData) -> tuple[str, ...]:
    return tuple(dict.fromkeys(key for key in data.keys if key))


def _render_into(
    name: str,
    pk: int | None,
    params: dict[str, Any],
    *,
    inline: bool,
    no_preserve: bool = False,
    request=None,
) -> tuple[str, ComponentData]:
    spec = get_spec(name)
    data = spec.build(request, pk, params)
    context = dict(data.context)
    context["component_inline"] = inline
    # Propagate the container's decision to every inline descendant: when an
    # inlined container response is swapped, htmx pantries *all* preserved nodes
    # in the fragment and loses nested ones whose parents were restored first.
    context["component_no_preserve"] = no_preserve
    html = render_to_string(spec.template, context, request=request)
    subscribe(() if data.immutable else _collect_keys(data))
    return html, data


def _render_request(request, name: str, pk: int | None, params: dict[str, Any]) -> HttpResponse:  # pylint: disable=too-many-locals
    full = request.GET.get("render") != "htmx"
    spec = get_spec(name)

    # ETag-before-render: a conditional revalidation whose keys have not
    # moved (publish sequences + scoped digest) answers ``204`` here, before
    # ``build()`` runs a single query.  Only our own htmx client may use it
    # (see ``_is_client_revalidation``); entries are never stored for
    # immutable components, so their long-cache contract is untouched.
    seq_at_start = publish_sequence()
    cache_key = (
        "component",
        name,
        pk,
        full,
        tuple(sorted(_clean_params(params).items())),
        _request_identity(request),
    )
    if request.headers.get("X-AgentOne-ETag") == "1":
        entry = _fresh_entry(cache_key, request.headers.get("If-None-Match"))
        if entry is not None:
            subscribe(entry.keys)
            response = HttpResponse()
            response["Vary"] = "Cookie, X-AgentOne-ETag"
            response["Cache-Control"] = "private, no-cache"
            response["ETag"] = entry.etag
            response.status_code = 204
            return response

    data = spec.build(request, pk, params)
    context = dict(data.context)
    # ``render=full`` always inlines children.  ``render=htmx`` emits child
    # placeholders unless the builder opts into inline children (useful for
    # list/thread containers that would otherwise fan out many placeholder loads).
    inline_children = bool(data.context.get("inline_children"))
    context["component_inline"] = full or inline_children
    # A container response that inlines its children is itself the preserved
    # root of the swap.  htmx 2 restores a preserved root by deleting the new
    # root together with every nested preserved node, then removes those nodes
    # from its pantry because their replacements are gone.  That leaves every
    # nested component (e.g. a tool card's summary) blank after a thread reset.
    # Inline children are freshly rendered by this response, so they do not
    # need preserving — only the root wrapper does.
    context["component_no_preserve"] = inline_children and not full
    html = render_to_string(spec.template, context, request=request)
    keys = () if data.immutable else _collect_keys(data)
    subscribe(keys)

    response = HttpResponse()
    response["Vary"] = "Cookie, X-AgentOne-ETag"
    if data.immutable:
        response["Cache-Control"] = "private, max-age=31536000, immutable"
    else:
        response["Cache-Control"] = "private, no-cache"

    etag = _etag(html)
    response["ETag"] = etag
    if not data.immutable:
        # Record this render's keys/sequences/digest so the *next* conditional
        # revalidation can skip build+render entirely.  The union covers keys
        # builders registered for nested triggers beyond ``ComponentData.keys``.
        _store_entry(
            cache_key,
            etag,
            tuple(dict.fromkeys((*keys, *registered_keys()))),
            seq_at_start,
        )
    if not data.immutable and _is_client_revalidation(request, etag):
        response.status_code = 204
        return response

    response.content = _wrap(
        name, pk, params, html, etag=etag, keys=keys, reset=bool(getattr(data, "reset", True))
    )
    response["Content-Length"] = str(len(response.content))
    return response


@require_GET
def render_component(request, name: str, pk: int | None = None):
    """Serve one component (``/app/c/<name>[/<pk>]``)."""
    params = {key: request.GET.get(key) for key in request.GET if key != "render"}
    return _render_request(request, name, pk, params)


@require_GET
def section_sidebar(request, section: str):
    """Serve one section's sidebar component (``/app/chats/sidebar``)."""
    name = f"{section}-sidebar"
    if name not in _REGISTRY:
        raise Http404(f"no sidebar for {section}")
    params = {key: request.GET.get(key) for key in request.GET if key != "render"}
    return _render_request(request, name, None, params)


def render_component_ref(context, name: str, pk=None, params=None) -> str:
    """Template-tag entry point: inline render or placeholder."""
    params = params or {}
    if context.get("component_inline"):
        request = context.get("request")
        html, data = _render_into(
            name,
            pk,
            params,
            inline=True,
            no_preserve=bool(context.get("component_no_preserve")),
            request=request,
        )
        return mark_safe(
            _wrap(
                name,
                pk,
                params,
                html,
                etag=None,
                keys=() if data.immutable else _collect_keys(data),
                reset=bool(getattr(data, "reset", True)),
                preserve=not context.get("component_no_preserve"),
            )
        )
    return mark_safe(_wrap(name, pk, params, "", etag=None, keys=(), reset=True, placeholder=True))



# ---------------------------------------------------------------------------
# Section sidebar helper (used by feature modules)
# ---------------------------------------------------------------------------

def build_section_sidebar(section: str, keys_fn):
    """Build function for a standard section sidebar component."""
    def build(request, pk, params):
        from webui.core.layout import SIDEBAR_TEMPLATES, component_sidebar_url, sidebar_context

        context = sidebar_context(request, section, active_id=None)
        context.update(
            {
                "section": section,
                "sidebar_template": SIDEBAR_TEMPLATES[section],
                "sidebar_base_url": component_sidebar_url(section, {}),
            }
        )
        return ComponentData(context, tuple(keys_fn(context)))

    return build


def register_section_sidebar(section: str, keys_fn):
    register(
        ComponentSpec(
            name=f"{section}-sidebar",
            template="layout/_sidebar_frame.html",
            build=build_section_sidebar(section, keys_fn),
            url_name=f"{section}_sidebar",
        )
    )


# ---------------------------------------------------------------------------
# Feature component registration
# ---------------------------------------------------------------------------

def register_feature_components():
    """Import feature modules so they register their components/sidebars."""
    from webui.features.chats.components import register_chat_components
    from webui.features.chats import sidebar as chats_sidebar
    from webui.features.dashboard.components import register_dashboard_components
    from webui.features.dashboard import sidebar as dashboard_sidebar
    from webui.features.agents import sidebar as agents_sidebar
    from webui.features.projects import sidebar as projects_sidebar
    from webui.features.workspaces import sidebar as workspaces_sidebar
    from webui.features.skills import sidebar as skills_sidebar
    from webui.features.cron import sidebar as cron_sidebar
    from webui.features.collections import sidebar as collections_sidebar
    from webui.features.flows import sidebar as flows_sidebar
    from webui.features.workitems import sidebar as workitems_sidebar
    from webui.features.memory import sidebar as memory_sidebar
    from webui.features.insights import sidebar as insights_sidebar
    from webui.features.logs import sidebar as logs_sidebar
    from webui.features.settings import sidebar as settings_sidebar

    register_chat_components()
    chats_sidebar.register_sidebar_component("chats")
    register_dashboard_components()
    dashboard_sidebar.register_sidebar_component()
    agents_sidebar.register_sidebar_component()
    projects_sidebar.register_sidebar_component()
    workspaces_sidebar.register_sidebar_component()
    skills_sidebar.register_sidebar_component()
    cron_sidebar.register_sidebar_component()
    collections_sidebar.register_sidebar_component()
    flows_sidebar.register_sidebar_component()
    workitems_sidebar.register_sidebar_component()
    memory_sidebar.register_sidebar_component()
    insights_sidebar.register_sidebar_component()
    logs_sidebar.register_sidebar_component()
    settings_sidebar.register_sidebar_component()


register_feature_components()
