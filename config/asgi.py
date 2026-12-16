import asyncio
import logging
import os
import sys
import threading
import time

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

import django
django.setup()

from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext, sync_to_async
from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from config.database import close_request_connections
from django.core.asgi import get_asgi_application
from django.urls import re_path

from webui.core.events import EventsConsumer

# ---------------------------------------------------------------------------
# Shared bounded sync pool (the structural leak fix)
#
# Django's ASGIHandler enters a fresh ThreadSensitiveContext per HTTP
# request, creating a ThreadPoolExecutor(max_workers=1) whose thread is shut
# down in __aexit__. When Daphne destroys a cancelled task under load, that
# __aexit__ never runs and the executor thread (plus its thread-local DB
# connection) leaks — 885 threads / 374 MariaDB Sleep connections nine
# minutes after one restart (2026-12-16), despite cancellation cleanup.
#
# Instead, install ONE process-wide ThreadSensitiveContext backed by a
# bounded pool before the server starts: the contextvar is set here while
# still on the main thread, so every task Daphne/Twisted later creates
# inherits it, Django's per-request context becomes a no-op (already set),
# and all thread-sensitive sync work runs on <= _SHARED_SYNC_WORKERS pooled
# threads. Threads and connections are then capped by pool size no matter
# how tasks die. Hops of one request may run on different pooled threads;
# that is safe here because Django DB connections are thread_critical
# locals (a pooled thread simply holds its own, bounded) and sync_to_async
# propagates contextvars into the worker.
# ---------------------------------------------------------------------------

_SHARED_SYNC_WORKERS = 48
_SHARED_EXECUTOR_IDS: set[int] = set()
_shared_sync_context = None
_shared_sync_executor = None
if os.environ.get("AGENTONE_SHARED_SYNC_POOL") == "1":
    # NOTE (2026-12-16): enabling this deadlocked the UI under load — all
    # pool threads parked in async_to_sync bridges waiting for loop tasks
    # whose sync hops were queued behind them on the same pool. Per-request
    # executors avoid that cycle (a fresh thread always exists to make
    # progress), at the cost of the leak the sweep below bounds. Kept
    # env-gated for experimentation; do not enable without a bridge-safe
    # fallback (e.g. separate pools per hop depth).
    _shared_sync_context = ThreadSensitiveContext()
    _shared_sync_executor = ThreadPoolExecutor(
        max_workers=_SHARED_SYNC_WORKERS, thread_name_prefix="asgi-sync"
    )
    SyncToAsync.context_to_thread_executor[_shared_sync_context] = _shared_sync_executor
    SyncToAsync.thread_sensitive_context.set(_shared_sync_context)
    _SHARED_EXECUTOR_IDS.add(id(_shared_sync_executor))

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Leaked-executor sweep
#
# Django's ASGI handler runs each request's sync work in a per-request
# ThreadSensitiveContext executor (ThreadPoolExecutor(max_workers=1)) and
# shuts it down in __aexit__. When Daphne *destroys* a cancelled task (the
# "took too long to shut down and was killed" path), __aexit__ never runs:
# the executor thread parks in queue.get forever, retaining its Django
# thread-local DB connection (observed 2026-12-16: 185 parked threads /
# 118 MariaDB Sleep connections 17 minutes after a restart, despite the
# per-request connection close in CloseOldConnectionsMiddleware).
#
# This daemon thread reaps executors that have been continuously idle for
# _IDLE_REAP_SECONDS: pop them from asgiref's registries (the next
# sync_to_async in that context recreates one) and shutdown(wait=False).
# shutdown never interrupts a running job; the parked thread wakes on the
# sentinel, exits, and its thread-local DB connection dies with it.
# ---------------------------------------------------------------------------

_SWEEP_INTERVAL_SECONDS = 15.0
_IDLE_REAP_SECONDS = 30.0
_idle_since: dict[int, float] = {}


def _executor_is_idle(executor) -> bool:
    """True if no job is queued or running in *executor* right now."""
    try:
        if not executor._work_queue.empty():  # pylint: disable=protected-access
            return False
    except Exception:  # pylint: disable=broad-except
        return False
    threads = [t for t in list(getattr(executor, "_threads", ()) or ()) if t.is_alive()]
    if not threads:
        return True
    frames = sys._current_frames()
    for thread in threads:
        frame = frames.get(thread.ident)
        if frame is None:
            continue
        # Innermost frame: queue.SimpleQueue.get while parked in _worker.
        if frame.f_code.co_name == "get" and frame.f_code.co_filename.replace("\\", "/").endswith("queue.py"):
            continue
        if frame.f_code.co_name == "_worker" and frame.f_code.co_filename.replace("\\", "/").endswith("thread.py"):
            continue
        return False
    return True


def _reap_idle_executors(now: float | None = None) -> int:
    """Shutdown executors idle for >= _IDLE_REAP_SECONDS. Returns count."""
    now = time.monotonic() if now is None else now
    reaped = 0
    live_ids: set[int] = set()
    for registry in (SyncToAsync.context_to_thread_executor, AsyncToSync.context_to_thread_executor):
        try:
            items = list(registry.items())
        except Exception:  # pylint: disable=broad-except
            continue
        for key, executor in items:
            if id(executor) in _SHARED_EXECUTOR_IDS:
                continue  # process-wide shared pool: never reap
            live_ids.add(id(executor))
            if not _executor_is_idle(executor):
                _idle_since.pop(id(executor), None)
                continue
            first_idle = _idle_since.setdefault(id(executor), now)
            if now - first_idle < _IDLE_REAP_SECONDS:
                continue
            try:
                registry.pop(key, None)
            except Exception:  # pylint: disable=broad-except
                pass
            _idle_since.pop(id(executor), None)
            try:
                executor.shutdown(wait=False)
                reaped += 1
            except Exception:  # pylint: disable=broad-except
                pass
    for stale_id in [eid for eid in _idle_since if eid not in live_ids]:
        _idle_since.pop(stale_id, None)
    return reaped


def _sweep_loop() -> None:
    while True:
        time.sleep(_SWEEP_INTERVAL_SECONDS)
        try:
            reaped = _reap_idle_executors()
        except Exception:  # pylint: disable=broad-except
            log.exception("ASGI executor sweep failed")
            continue
        if reaped:
            log.warning("ASGI executor sweep reaped %d idle executor(s)", reaped)


_sweep_thread = threading.Thread(target=_sweep_loop, name="asgi-executor-sweep", daemon=True)
_sweep_thread.start()


def _close_connections_on_cancel(app):
    """Run *app*, and if the task is cancelled, close DB connections.

    Daphne cancels the application task when a client disconnects mid-request
    (htmx swaps do this routinely) or when the instance is killed at shutdown.
    The sync worker thread keeps running the abandoned work to completion,
    but Django's ASGI handler never sends ``request_finished``, so its usual
    per-request connection close never happens — one MariaDB connection leaked
    per cancelled request until error 1040 "Too many connections"
    (2026-12-16). The sync ``CloseOldConnectionsMiddleware`` covers the HTTP
    handler chain; this wrapper covers everything else (notably the
    thread-sensitive session/auth lookups in ``AuthMiddlewareStack`` and any
    other sync-to-async hops) by queueing a connection close on the same
    thread-sensitive executor right behind the abandoned work, plus one on
    the shared pool. ``asyncio.shield`` keeps the cleanup alive even if
    Daphne cancels a second time while waiting for it.
    """
    async def wrapped(scope, receive, send):
        try:
            await app(scope, receive, send)
        except asyncio.CancelledError:
            for thread_sensitive in (True, False):
                try:
                    await asyncio.shield(
                        sync_to_async(
                            close_request_connections,
                            thread_sensitive=thread_sensitive,
                        )()
                    )
                except asyncio.CancelledError:
                    pass  # shielded task keeps running in the background
                except Exception:  # pylint: disable=broad-except
                    pass
            raise
    return wrapped


# The UI's per-tab event stream is a WebSocket: HTTP/1.1's six-connection cap
# (and Chrome counting EventSource streams against it) starves new tabs once
# five or six are open.  HTTP stays on Django's ASGI application.
application = _close_connections_on_cancel(ProtocolTypeRouter({
    "http": get_asgi_application(),
    "websocket": AuthMiddlewareStack(URLRouter([
        re_path(r"^app/ws/events/$", EventsConsumer.as_asgi()),
    ])),
}))
