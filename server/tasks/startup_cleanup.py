"""
One-time startup cleanup task, split out of ``recovery_scheduler``.

Runs the recovery passes immediately so orphaned state left over from a
previous run (lost Celery messages, ACTIVE_QUEUED calls, QUEUED runs,
stale runtime folders) is cleaned up right away instead of waiting for a
recovery pass.  Dispatched once at startup by ``python3 manage.py server run``
(``launcher/management/commands/server.py``).
"""

from __future__ import annotations

from celery import shared_task


@shared_task(name="tasks.startup_cleanup")
def startup_cleanup() -> None:
    """One-time startup cleanup — called when the server starts.

    Runs the recovery passes immediately so orphaned state left over from a
    previous run (lost Celery messages, ACTIVE_QUEUED calls, QUEUED runs) is
    recovered right away instead of waiting up to 60s for the recovery pass.
    """
    from server.tasks.recovery_scheduler import (
        _cancel_duplicate_queries,
        _cleanup_orphaned_session_folders,
        _cleanup_stale_runtime_folders,
        _fail_ancient_parked_calls,
        _recover_stale_queries,
        _recover_stuck_calls,
        _release_queued_calls,
        _resolve_stuck_waiting_runs,
        _timeout_active_runs,
    )

    for pass_ in (
        _cleanup_stale_runtime_folders,
        _cleanup_orphaned_session_folders,
        _ensure_agentone_home_workspace,
        _timeout_active_runs,
        _cancel_duplicate_queries,
        _clear_stale_compaction_flags,
        _fail_ancient_parked_calls,
        _recover_stuck_calls,
        _redispatch_queued_runs,
        _fail_orphaned_active_runs,
        _resolve_stuck_waiting_runs,
        _recover_stale_queries_startup,
        _release_queued_calls,
        _cleanup_orphaned_terminals,
    ):
        try:
            pass_()
        except Exception as e:
            print(f"[startup-cleanup] error in {pass_.__name__}: {e}")


def _redispatch_queued_runs() -> None:
    """Re-dispatch every NEW/QUEUED run — at startup all of them are orphaned.

    ``server run`` invokes startup cleanup synchronously before any worker
    starts, so no live process can hold these runs' Celery messages: a
    ``QUEUED`` run's message died with the previous worker (it stays in the
    broker's unacked set until the visibility timeout), and a ``NEW`` run
    died between ``AgentTaskRun.create()`` and ``apply_async()``.

    Unlike the deprecated recovery pass, which only re-dispatches runs idle
    for >15 minutes (a grace period for a *live* system), startup needs no
    age cutoff — and re-dispatch-while-queued is harmless anyway: the
    ``QUEUED → ACTIVE`` / ``ACTIVE_QUEUED → ACTIVE_RUNNING`` paired
    transition admits exactly one executor, duplicates no-op.

    Runs after ``_recover_stuck_calls`` so its cancelled-root handling
    (fail the runs, force-end the call) has already terminalised the calls
    that must never start again.
    """
    from runtime.tasks.run_scheduler import RunScheduler
    from server.models.enums.task_enums import TaskRunStatus
    from server.models.tasks.agent_task_run import AgentTaskRun
    from server.tasks.task_dispatcher import celery_delay

    # NEW: never dispatched — apply_async flips NEW → QUEUED and enqueues.
    for run in AgentTaskRun.objects.filter(
        status=TaskRunStatus.NEW
    ).order_by("pk"):
        try:
            run.apply_async()
            print(f"[startup-cleanup] dispatched NEW run {run.pk} of call {run.agent_task_call_id}")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[startup-cleanup] error dispatching NEW run {run.pk}: {e}")

    # QUEUED: dispatched once, but the message was lost with the old worker.
    for run in AgentTaskRun.objects.filter(
        status=TaskRunStatus.QUEUED
    ).order_by("pk"):
        try:
            celery_delay(RunScheduler._apply_async, run.pk)
            print(f"[startup-cleanup] re-dispatched orphaned QUEUED run {run.pk} of call {run.agent_task_call_id}")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[startup-cleanup] error re-dispatching QUEUED run {run.pk}: {e}")


def _fail_orphaned_active_runs() -> None:
    """Fail ACTIVE_RUNNING calls whose worker died with the previous process.

    Startup counterpart of step 3 in the deprecated
    ``recovery_scheduler._recover_stuck_calls``: same two orphan shapes
    (no ACTIVE run at all / ACTIVE run whose worker is gone), but **no**
    age or liveness cutoff.  Startup cleanup runs synchronously before
    any worker starts, so there is no live executor to protect and no
    response can still be streaming — every ACTIVE_RUNNING call is
    workerless by definition.  (Regression: seven ``call_llm_direct``
    calls started 03:33Z, worker restarted 03:39Z, and the 15-minute
    cutoff left them ACTIVE forever.)

    Retry semantics are unchanged: non-ancient calls fail their runs
    through the normal FAILURE path so the retry budget bounds
    re-attempts; ancient calls (see ``TURN_DEATH_AGE``) are failed
    outright instead of replaying dead context.
    """
    from django.utils import timezone

    from runtime.tasks.call_fsm import TaskCallStateMachine
    from runtime.tasks.call_scheduler import CallScheduler
    from runtime.tasks.run_fsm import TaskRunStateMachine
    from server.models.enums.task_enums import (
        TaskCallStatusDetail,
        TaskRunStatus,
    )
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.tasks.agent_task_run import AgentTaskRun
    from server.tasks.recovery_scheduler import _is_ancient

    for call in AgentTaskCall.objects.filter(
        status_detail=TaskCallStatusDetail.ACTIVE_RUNNING,
    ).order_by("pk"):
        try:
            active_runs = list(
                AgentTaskRun.objects.filter(
                    agent_task_call=call, status=TaskRunStatus.ACTIVE
                )
            )
            if not active_runs:
                # Worker died before/after the run row: fail every
                # non-terminal run, then retry or fail the call.
                for _run in AgentTaskRun.objects.filter(
                    agent_task_call=call,
                ).exclude(status__in=[TaskRunStatus.SUCCESS, TaskRunStatus.FAILURE]):
                    _run.atomic_update(
                        status=TaskRunStatus.FAILURE,
                        ended_at=timezone.now(),
                    )
                if (
                    not _is_ancient(call.updated_at)
                    and call.max_retries > 0
                    and call.retry_count < call.max_retries
                    and TaskCallStateMachine.schedule_retry(
                        call.pk, call.retry_delay, call.max_retries
                    )
                ):
                    print(f"[startup-cleanup] retrying orphaned ACTIVE_RUNNING call {call.pk}")
                    continue
                if TaskCallStateMachine.fail(call.pk):
                    CallScheduler._on_taskcall_ended(
                        call.pk, 0, TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION
                    )
                    print(f"[startup-cleanup] failed orphaned ACTIVE_RUNNING call {call.pk}")
                continue

            ancient = _is_ancient(call.updated_at)
            failed_pks: list[int] = []
            for run in active_runs:
                if not TaskRunStateMachine.fail(run.pk):
                    continue
                failed_pks.append(run.pk)
                if ancient:
                    print(
                        f"[startup-cleanup] failed ancient run {run.pk} "
                        f"of call {call.pk} — no retry, context dead "
                        f"since {call.updated_at}"
                    )
                else:
                    CallScheduler.on_taskrun_ended(run.pk, TaskRunStatus.FAILURE)
                    print(
                        f"[startup-cleanup] failed workerless ACTIVE run {run.pk} "
                        f"of call {call.pk} — no progress since {call.updated_at}"
                    )
            if ancient and failed_pks and TaskCallStateMachine.fail(call.pk):
                CallScheduler._on_taskcall_ended(
                    call.pk,
                    failed_pks[-1],
                    TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION,
                )
                print(f"[startup-cleanup] failed ancient ACTIVE_RUNNING call {call.pk}")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[startup-cleanup] error recovering ACTIVE_RUNNING call {call.pk}: {e}")


def _clear_stale_compaction_flags() -> None:
    """Close compaction fences left behind by a worker crash/restart.

    The normal release happens in ``CallScheduler._on_taskcall_ended``.  A
    process that died mid-compaction cannot run that hook; here we drop any
    flag whose owning ``compact_turn`` call no longer exists or has ended.
    """
    from runtime.session.compaction_guard import compaction_state
    from server.models.sessions.session import SessionModel

    session_ids = SessionModel.objects.filter(is_compacting=True).values_list("pk", flat=True)
    for session_id in session_ids:
        try:
            compaction_state(session_id)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[startup-cleanup] error clearing compaction flag for {session_id}: {e}")


def _ensure_agentone_home_workspace() -> None:
    """Ensure the single AgentOne home workspace exists (idempotent).

    Formerly this pass also minted a workspace per collection (agents,
    skills, cronjobs). All assistant sessions now bind to AgentOne home,
    the project's primary workspace, or an explicitly selected workspace —
    so only the home row is needed.
    """
    from runtime.workspace.workspaces import Workspaces

    Workspaces.agentone_home_workspace()


def _recover_stale_queries_startup() -> None:
    """Startup variant: restart every ACTIVE/WAITING query, ignoring liveness."""
    from server.tasks.recovery_scheduler import _recover_stale_queries

    _recover_stale_queries(startup=True)


def _cleanup_orphaned_terminals() -> None:
    """Kill tmux sessions with no live TerminalSession row (reboot leftovers)."""
    from runtime.terminal import cleanup_orphans

    cleaned = cleanup_orphans()
    if cleaned:
        print(f"[startup-cleanup] removed {cleaned} orphaned terminal(s)")


def _recover_active_queries(*args, **kwargs):
    from server.tasks.recovery_scheduler import _recover_stale_queries

    kwargs.setdefault("startup", True)
    return _recover_stale_queries(*args, **kwargs)


def _recover_stale_queries(*args, **kwargs):
    # Startup context: be aggressive by default.
    from server.tasks.recovery_scheduler import _recover_stale_queries as _rsq

    if not (args or kwargs):
        kwargs = dict(kwargs)
        kwargs.setdefault("startup", True)
    return _rsq(*args, **kwargs)
