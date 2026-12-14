"""Celery task dispatcher bridging runtime method calls to async workers."""

from __future__ import annotations

import logging
from typing import Any, Callable

from celery import shared_task
from django.db import OperationalError, close_old_connections

logger = logging.getLogger(__name__)


def _is_db_gone_away(exc: BaseException) -> bool:
    """Return True for stale/dropped MySQL connection errors worth retrying."""
    markers = ("2006", "2013", "server has gone away", "lost connection to mysql server")
    if isinstance(exc, OperationalError):
        msg = str(exc).lower()
        if any(m in msg for m in markers):
            return True
        orig = getattr(exc, "__cause__", None)
        if orig is not None:
            orig_msg = str(orig).lower()
            if any(m in orig_msg for m in markers):
                return True
    return False


@shared_task(bind=True, max_retries=3)
def _celery_run(
    self,
    classname: str,
    fname: str,
    parent_ctx_id: int | None,
    *args: Any,
    **kwargs: Any,
) -> None:
    """Execute a runtime method inside a restored parent context on a worker."""
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.tasks.agent_task_run import AgentTaskRun
    from runtime.context_manager import ContextTracker
    from runtime.tasks.call_scheduler import CallScheduler
    from runtime.tasks.run_scheduler import RunScheduler

    parent_ctx = None

    logger.debug("_celery_run %s %s %s", classname, fname, parent_ctx_id)
    try:
        if parent_ctx_id:
            parent_ctx = AgentTaskRun.objects.get(pk=parent_ctx_id)

        with ContextTracker(parent_ctx):
            if classname == "AgentTaskCall":
                _class = AgentTaskCall
            elif classname == "AgentTaskRun":
                _class = AgentTaskRun
            elif classname == "CallScheduler":
                _class = CallScheduler
            elif classname == "RunScheduler":
                _class = RunScheduler
            f = getattr(_class, fname)
            f(*args, **kwargs)
    except OperationalError as exc:
        if _is_db_gone_away(exc):
            close_old_connections()
            countdown = min(2 ** self.request.retries, 8)
            raise self.retry(exc=exc, countdown=countdown)
        raise



def celery_delay(func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Dispatch *func* to Celery, capturing the current parent context PK."""
    from runtime.context_manager import ContextTracker

    parent_id = ContextTracker.current.pk if ContextTracker.current else None
    class_name, function_name = func.__qualname__.split(".", 1)
    logger.debug("celery_delay %s %s", class_name, parent_id)
    _celery_run.delay(class_name, function_name, parent_id, *args, **kwargs)
