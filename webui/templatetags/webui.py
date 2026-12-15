"""Small template filters used by the htmx fragments."""

from __future__ import annotations

import os
from functools import lru_cache

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static as static_url
from django.utils import timezone
from django.utils.safestring import mark_safe

from webui.core.markdown import render_markdown

register = template.Library()


@register.simple_tag(takes_context=True, name="component")
def component_tag(context, name, pk=None, **params):
    """Render one independently cacheable component.

    Inline (full document) mode emits the rendered element with its own SSE
    trigger; htmx mode emits a placeholders that loads from the component URL
    and is preserved across parent swaps.
    """
    from webui.core.components import render_component_ref

    return render_component_ref(context, name, pk, params)


@register.simple_tag(name="hx_disinherit")
def hx_disinherit() -> str:
    """Emit ``hx-disinherit`` for a container that sets inheritable htmx attrs.

    Containers other than component wrappers (panel bodies, boards, filter
    forms) also carry ``hx-target``/``hx-swap`` for their own refreshes.  They
    must stop descendants from inheriting those attributes, or a boosted link
    inside them would be swapped into the container instead of navigating.
    """
    from webui.core.components import HX_DISINHERIT

    return mark_safe(f'hx-disinherit="{HX_DISINHERIT}"')


@lru_cache(maxsize=512)
def _static_mtime(path: str) -> int | None:
    """Mtime of *path* (``None`` when it cannot be found/stated), cached per path.

    Asset paths and mtimes do not change at runtime — a deploy restarts the
    process — so the finder lookup + ``stat`` the tag used to run on every
    call are pure repeated filesystem work (~11 assets per page render).
    """
    try:
        return int(os.path.getmtime(finders.find(path)))
    except (TypeError, OSError):
        return None


@register.simple_tag(name="static_v")
def static_v(path: str) -> str:
    """Static URL with an mtime cache-buster.

    Whitenoise caches non-hashed asset names, so a browser can keep serving an
    old ``app.js`` after a deploy.  Appending the file mtime makes the URL
    change whenever the asset does.
    """
    url = static_url(path)
    mtime = _static_mtime(path)
    if mtime is None:
        return url
    return f"{url}?v={mtime}"


@register.filter(name="get_item")
def get_item(mapping, key):
    """Look up *key* in a dict from a template (``mapping|get_item:key``)."""
    try:
        return mapping.get(key)
    except AttributeError:
        return None


@register.filter(name="markdown", is_safe=True)
def markdown_filter(value) -> str:
    """Render *value* as sanitised markdown (cached)."""
    return mark_safe(render_markdown(str(value or "")))


@register.filter(name="reltime")
def reltime(value) -> str:
    """Compact relative time: ``now``, ``4m``, ``3h``, ``2d``, ``5w``, ``1y``."""
    if not value:
        return ""
    try:
        seconds = (timezone.now() - value).total_seconds()
    except Exception:  # pylint: disable=broad-exception-caught
        return ""
    if seconds < 0:
        return "now"
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    if seconds < 7 * 86400:
        return f"{int(seconds // 86400)}d"
    if seconds < 365 * 86400:
        return f"{int(seconds // (7 * 86400))}w"
    return f"{int(seconds // (365 * 86400))}y"


@register.filter(name="intcomma")
def intcomma(value) -> str:
    """Format an integer with thousands separators (``1,234``)."""
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return f"{int(number):,}"
    return f"{number:,.2f}".rstrip("0").rstrip(".")


@register.filter(name="clock")
def clock(value) -> str:
    """Wall-clock time in the active timezone (``HH:MM``)."""
    if not value:
        return ""
    try:
        value = timezone.localtime(value)
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    try:
        return value.strftime("%H:%M")
    except Exception:  # pylint: disable=broad-exception-caught
        return ""
