"""Bounded prev_message-chain ordering for long chat threads.

``build_thread``/``build_thread_older`` (in ``thread.py``) only need a tail
window, so for long sessions they walk the chain backwards from the unique
tail instead of loading every message pk and topologically sorting it in
Python.  Every walk is verified (unique tail, no branching inside the
window, no cycles, root-reached totals) and any irregularity returns
``None`` so the caller falls back to the full ordering in ``thread.py``.
"""

from __future__ import annotations

from typing import Any

from django.db import connection
from django.db.models import Count

from server.models.message import Message


#: At or below this many messages the full topological ordering in
#: :func:`_chain_ordered_pks` is cheaper than the walk-plus-verify path, and
#: it handles splices/branches/fork anchors exactly.  The walk only kicks in
#: where loading every pk actually hurts: long sessions showing a tail.
_FULL_ORDER_LIMIT = 256


def _chain_walk(session_model, seed_pk: int, max_nodes: int, end_pk: int | None = None):
    """Walk ``prev_message`` backwards from *seed_pk*, newest first.

    Returns ``[(pk, prev_pk), ...]`` in walk order (seed first), capped at
    *max_nodes*, or ``None`` when the walk cannot be trusted (seed missing
    or a cycle repeats a pk) — the caller then falls back to the full
    topological ordering.
    """
    # One indexed pk lookup per step, bounded by the window being collected.
    # (A recursive CTE would be one query, but MariaDB rejects recursive CTEs
    # over this table in practice; the window is at most a few hundred steps,
    # and the caller verifies the result before trusting it.)
    walked: list[tuple[int, int | None]] = []
    seen: set[int] = set()
    current: int | None = seed_pk
    try:
        while current is not None and len(walked) < max_nodes:
            if current in seen:
                return None  # prev_message cycle: let the full ordering degrade
            seen.add(current)
            scoped = Message.objects.filter(session=session_model, pk=current)
            if end_pk is not None:
                scoped = scoped.filter(pk__lte=end_pk)
            row = scoped.values_list("pk", "prev_message_id").first()
            if row is None:
                break
            walked.append((int(row[0]), int(row[1]) if row[1] is not None else None))
            current = row[1]
            if end_pk is not None and current is not None and current > end_pk:
                break
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    if not walked or walked[0][0] != seed_pk:
        return None
    return walked


def _unique_chain_tail(session_model, end_pk: int | None = None) -> int | None:
    """The conversation tail pk, or ``None`` when there is not exactly one.

    A tail is a message no in-session message points back to.  Branched or
    multi-chain sessions have several tails and fall back to the full
    topological ordering.
    """
    meta = Message._meta
    quote = connection.ops.quote_name
    table = quote(meta.db_table)
    pk_col = quote(meta.pk.column)
    prev_col = quote(meta.get_field("prev_message").column)
    session_col = quote(meta.get_field("session").column)
    end_clause = f"AND t.{pk_col} <= %s" if end_pk is not None else ""
    sql = f"""
        SELECT t.{pk_col} FROM {table} t
        WHERE t.{session_col} = %s {end_clause}
          AND NOT EXISTS (
              SELECT 1 FROM {table} c
              WHERE c.{session_col} = %s AND c.{prev_col} = t.{pk_col}
          )
        ORDER BY t.{pk_col} DESC LIMIT 2
    """
    params: list[Any] = [session_model.pk]
    if end_pk is not None:
        params.append(end_pk)
    params.append(session_model.pk)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            tails = [int(row[0]) for row in cursor.fetchall()]
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    return tails[0] if len(tails) == 1 else None


def _walk_window_is_linear(session_model, pks: list[int]) -> bool:
    """Whether no walked node has a side branch that could interleave.

    Topo order interleaves a second child of a walked node among the walked
    chain by pk; if every walked node has at most one in-session child, the
    walked order *is* the topo order for this window.
    """
    if not pks:
        return True
    counts = (
        Message.objects.filter(session=session_model, prev_message_id__in=pks)
        .values("prev_message_id")
        .annotate(children=Count("pk"))
    )
    return all(row["children"] <= 1 for row in counts)


def _select_thread_pks(session_model, limit: int, end_pk, around_pk):  # pylint: disable=too-many-return-statements,too-many-branches
    """The pk window :func:`build_thread` should render, or ``None`` to fall
    back to the full topological ordering (see :func:`_chain_ordered_pks`)."""
    scoped = Message.objects.filter(session=session_model)
    if end_pk is not None:
        scoped = scoped.filter(pk__lte=end_pk)
    total = scoped.count()
    if total <= max(limit * 2, _FULL_ORDER_LIMIT):
        return None
    tail = _unique_chain_tail(session_model, end_pk)
    if tail is None:
        return None

    if around_pk is None:
        walked = _chain_walk(session_model, tail, limit, end_pk)
        if walked is None or (len(walked) < limit and len(walked) != total):
            return None
        selected = [pk for pk, _prev in reversed(walked)]
        return selected if _walk_window_is_linear(session_model, selected) else None

    half = max(1, limit // 2)
    # Walk from the tail far enough to either find the anchor in the merged
    # window or prove it sits in the disjoint-anchor case.
    walked = _chain_walk(session_model, tail, limit * 2 + half + 1, end_pk)
    if walked is None:
        return None
    if len(walked) < limit * 2 + half + 1 and len(walked) != total:
        # Walk reached the root short of the scoped total: disconnected or
        # cyclic nodes exist that the tail walk cannot see.
        return None
    walked_pks = [pk for pk, _prev in walked]
    if around_pk in walked_pks:
        distance = walked_pks.index(around_pk)  # steps back from the tail
        if distance < limit:
            selected = [pk for pk, _prev in reversed(walked[:limit])]
        elif distance + half <= limit * 2:
            selected = [pk for pk, _prev in reversed(walked[: distance + half])]
        else:
            anchor_walk = _chain_walk(session_model, around_pk, half, end_pk)
            if anchor_walk is None:
                return None
            selected = [pk for pk, _prev in reversed(anchor_walk)] + [
                pk for pk, _prev in reversed(walked[:limit])
            ]
    else:
        if len(walked) <= limit * 2 + half and scoped.filter(pk=around_pk).exists():
            # Walk reached the root without meeting the anchor: it lives on a
            # disconnected chain the tail walk cannot see.
            return None
        if len(walked) <= limit * 2 + half:
            selected = [pk for pk, _prev in reversed(walked[:limit])]
        else:
            anchor_walk = _chain_walk(session_model, around_pk, half, end_pk)
            if anchor_walk is None:
                return None
            selected = [pk for pk, _prev in reversed(anchor_walk)] + [
                pk for pk, _prev in reversed(walked[:limit])
            ]
    return selected if _walk_window_is_linear(session_model, selected) else None


def _select_older_pks(session_model, before_pk: int, limit: int):
    """``(selected_pks, has_older)`` for the page before *before_pk*, or
    ``None`` to fall back to the full topological ordering."""
    total = Message.objects.filter(session=session_model).count()
    if total <= max(limit * 2, _FULL_ORDER_LIMIT):
        return None
    if _unique_chain_tail(session_model) is None:
        return None
    walked = _chain_walk(session_model, before_pk, limit + 1)
    if walked is None:
        return None
    predecessors = [pk for pk, _prev in walked[1:]]
    if not _walk_window_is_linear(session_model, predecessors):
        return None
    if len(walked) == limit + 1:
        deepest_prev = walked[-1][1]
        has_older = deepest_prev is not None and Message.objects.filter(
            session=session_model, pk=deepest_prev
        ).exists()
    else:
        has_older = False
    return list(reversed(predecessors)), has_older
