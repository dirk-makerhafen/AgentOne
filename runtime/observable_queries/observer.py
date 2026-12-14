"""Per-request observation of live data.

A page render (or any component/fragment request) can carry the tab's client id
and the generation of the page it belongs to.  When it does, every read through
:mod:`runtime.observable_queries` subscribes the tab to the keys of that view
**before** the query runs.  A write that commits between the read and the tab
receiving the event is therefore impossible to miss: the tab was already
subscribed when the read returned.

Registration is server-authoritative.  The browser no longer scans the DOM for
``sse:`` triggers and POSTs a watch set.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterable

log = logging.getLogger(__name__)

__all__ = ["Observer", "activate", "current", "registered_keys", "subscribe"]


@dataclass(frozen=True)
class Observer:
    client_id: str
    generation: int


_current: ContextVar[Observer | None] = ContextVar("agentone_observer", default=None)
_registered: ContextVar[set[str] | None] = ContextVar(
    "agentone_observer_registered", default=None
)


def current() -> Observer | None:
    return _current.get()


def registered_keys() -> set[str]:
    """Keys subscribed so far in this render (empty outside a render).

    Component rendering snapshots this set so its ETag cache entry covers
    every key the builders read, including keys only registered for a
    nested trigger and not returned in ``ComponentData.keys``.
    """
    memo = _registered.get()
    return set(memo) if memo else set()


class _Activation:
    """Context manager that makes ``observer`` current for one render."""

    def __init__(self, observer: Observer):
        self.observer = observer
        self._token = None
        self._memo_token = None

    def __enter__(self) -> Observer:
        self._token = _current.set(self.observer)
        self._memo_token = _registered.set(set())
        return self.observer

    def __exit__(self, *exc_info: Any) -> None:
        if self._memo_token is not None:
            _registered.reset(self._memo_token)
        if self._token is not None:
            _current.reset(self._token)


def activate(observer: Observer):
    """Make ``observer`` current for the duration of the block."""
    return _Activation(observer)


def subscribe(keys: Iterable[str]) -> None:
    """Register keys for the active observer (no-op when none is active).

    Called *before* a query is evaluated, and again with a component's
    ``ComponentData.keys`` for builders that still hand-roll their queries.
    Repeated keys within one render cost nothing thanks to a per-render memo.
    """
    observer = _current.get()
    if observer is None:
        return
    keys = [key for key in dict.fromkeys(keys) if key]
    if not keys:
        return
    memo = _registered.get()
    if memo is None:
        memo = set()
        _registered.set(memo)
    new = [key for key in keys if key not in memo]
    if not new:
        return
    try:
        from server.models.observables import register_keys

        register_keys(observer.client_id, observer.generation, new)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # A Redis hiccup must never fail a render; the page still works for
        # this response and the socket's reset refetch registers again.
        log.warning(
            "Failed to register observable keys for %s: %s", observer.client_id, exc
        )
        return
    memo.update(new)
