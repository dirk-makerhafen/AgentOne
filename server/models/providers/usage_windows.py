"""Single-aggregate rate-limit usage windows over ``Response`` rows.

Historically every rate-limit tier (provider, offering, API key) issued up
to seven separate COUNT/SUM queries — one per minute/hour/day request and
token window — and admission checks re-ran them per key.  With 10-20
parallel tasks that multiplied into the dominant DB load (live processlist
showed the per-window ``COUNT(*)`` over ``server_response`` as a top
query).  :func:`window_stats` collapses a tier's six numbers into one
conditional aggregate, and :func:`grouped_window_stats` does the same for
every API key of a provider in a single grouped query.

Callers pass a queryset already scoped to the tier (provider / offering /
key); ``status="SUCCESS"`` is applied here so every caller counts exactly
what the old per-window helpers counted.

Both entry points also bound ``created_at`` below by the earliest window
threshold: rows older than that contribute zero to *every* window (the
minute/hour/day thresholds are all >= that bound), so the bound changes no
result while letting the optimizer range-scan only recent rows instead of
the tier's entire history — on the live DB that took per-check aggregates
from ~0.6-0.8 s scans of ~270k rows to ~1k-row index ranges.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import Count, Q, Sum
from django.utils import timezone

# Window keys, in the historical check order (parallel is handled separately
# by the ACTIVE census, never by these aggregates).
WINDOWS = ("rpm", "rph", "rpd", "tpm", "tph", "tpd")


def _thresholds(now):
    return {
        "minute": now - timedelta(seconds=60),
        "hour": now - timedelta(minutes=60),
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
    }


def _aggregates(now):
    """Conditional aggregates for the six windows at instant *now*."""
    t = _thresholds(now)
    return {
        "rpm": Count("pk", filter=Q(created_at__gte=t["minute"])),
        "rph": Count("pk", filter=Q(created_at__gte=t["hour"])),
        "rpd": Count("pk", filter=Q(created_at__gte=t["today"])),
        "tpm": Sum("prompt_tokens", filter=Q(created_at__gte=t["minute"]))
        + Sum("completion_tokens", filter=Q(created_at__gte=t["minute"])),
        "tph": Sum("prompt_tokens", filter=Q(created_at__gte=t["hour"]))
        + Sum("completion_tokens", filter=Q(created_at__gte=t["hour"])),
        "tpd": Sum("prompt_tokens", filter=Q(created_at__gte=t["today"]))
        + Sum("completion_tokens", filter=Q(created_at__gte=t["today"])),
    }


def _coerce(row) -> dict[str, int]:
    return {name: int(row.get(name) or 0) for name in WINDOWS}


def _lower_bound(now):
    """Earliest ``created_at`` any window can count (hour vs day-midnight)."""
    thresholds = _thresholds(now)
    return min(thresholds["today"], thresholds["hour"])


def window_stats(queryset, now=None) -> dict[str, int]:
    """All six usage windows for *queryset* in one aggregate query."""
    now = now or timezone.now()
    row = (
        queryset.filter(status="SUCCESS", created_at__gte=_lower_bound(now))
        .aggregate(**_aggregates(now))
    )
    return _coerce(row)


def grouped_window_stats(queryset, group_field, now=None) -> dict:
    """Per-group usage windows in one grouped aggregate query.

    *group_field* is a FK attname usable in ``values()`` (e.g.
    ``"query__apikey_id"``).  Groups with successes only outside every
    window are absent (the lower-bound filter excludes them) — callers
    treat absence as zeros.
    """
    now = now or timezone.now()
    rows = (
        queryset.filter(status="SUCCESS", created_at__gte=_lower_bound(now))
        .values(group_field)
        .annotate(**_aggregates(now))
    )
    return {row[group_field]: _coerce(row) for row in rows}


EMPTY_WINDOW_STATS = {name: 0 for name in WINDOWS}
