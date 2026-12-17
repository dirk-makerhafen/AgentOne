"""
Celery beat periodic task handling the 10-second time-driven wakeups:

  1. Data flow dispatch (streams/sets) and collection propagation
  2. WAITING_QUEUE     - release calls waiting to start (normal-path fallback
                         for the drain-in-``_on_taskcall_ended`` path)
  3. WAITING_RATELIMIT - re-check LLM capacity, release calls in FIFO order
  4. WAITING_RETRY     - release calls whose dont_start_before has passed
  5. NEW (scheduled)   - release calls with dont_start_before in the past
  6. Idle compaction   - dispatch ``compact_turn`` for quiet, oversized
                         sessions before their KV cache expires
  7. Hook reaping      - cancel expired session-hook runs, delete finished
                         ones (``runtime.hooks`` owns the logic)
  8. Session folders   - prune orphaned and empty ended-session folders
                         (throttled to once every 10 minutes)

Sibling one-minute tasks live in their own modules:

  * ``tasks.cron_scheduler``         - cron job dispatch (``cron_scheduler.py``)
  * ``tasks.sleep_guard_scheduler``  - keep-awake guard (``sleep_guard_scheduler.py``)
  * ``tasks.startup_cleanup``        - one-time startup cleanup (``startup_cleanup.py``)
  * ``tasks.tick_scheduler_recovery``- error recovery (``recovery_scheduler.py``)

Celery beat config (settings.py):

    CELERY_BEAT_SCHEDULE = {
        'agentone-scheduler': {
            'task': 'tasks.tick_scheduler',
            'schedule': 10.0,  # seconds
        },
        'agentone-cron-scheduler': {
            'task': 'tasks.cron_scheduler',
            'schedule': 60.0,  # seconds
        },
        'agentone-sleep-guard-scheduler': {
            'task': 'tasks.sleep_guard_scheduler',
            'schedule': 60.0,  # seconds
        },
    }
"""

from __future__ import annotations

import ast
import operator
import traceback
from typing import Any

from celery import shared_task
from django.utils import timezone


_TICK_LOCK_KEY = "agentone:tick-scheduler-lock"
_TICK_LOCK_SECONDS = 30
_TICK_LOCK_RENEW_SECONDS = 10.0

#: Max WAITING_QUEUE calls one tick attempts to release (oldest first;
#: the remainder waits for the next tick). Bounds the release pass — and
#: with it the whole tick body — when hundreds of calls are parked, e.g.
#: behind a workflow map fan-out.
_RELEASE_QUEUE_PER_TICK = 60


@shared_task(name="tasks.tick_scheduler")
def tick_scheduler() -> None:
    """Main scheduler tick - each routine is independent.

    Routines are isolated: a recurring error in one (e.g. a broken data-flow
    processor raising on every tick) must never starve the release passes
    behind it.

    A cache lease (token-checked, renewed by a heartbeat thread while the
    body runs) keeps ticks from overlapping: if a tick overruns its 10s
    beat, the next enqueue is dropped instead of running the same scans
    concurrently and doubling the load that caused the overrun.  The
    renewal matters: a fixed short lease expires mid-body under load, and
    each subsequent beat then starts another overlapping body until every
    worker is clogged with ticks.  Fail-open on cache errors.
    """
    import threading
    import uuid

    token = uuid.uuid4().hex
    lock_r = None
    stop_renewal = threading.Event()
    renewer = None
    try:
        from django.core.cache import cache

        lock_r = cache
        if not cache.add(_TICK_LOCK_KEY, token, _TICK_LOCK_SECONDS):
            return

        def _renew_lease() -> None:
            while not stop_renewal.wait(_TICK_LOCK_RENEW_SECONDS):
                try:
                    if lock_r.get(_TICK_LOCK_KEY) == token:
                        lock_r.touch(_TICK_LOCK_KEY, _TICK_LOCK_SECONDS)
                except Exception:  # pylint: disable=broad-exception-caught
                    return

        renewer = threading.Thread(target=_renew_lease, daemon=True, name="tick-lease-renewer")
        renewer.start()
    except Exception:  # pylint: disable=broad-exception-caught
        lock_r = None
    try:
        _tick_scheduler_body()
    finally:
        stop_renewal.set()
        if renewer is not None:
            renewer.join(timeout=1)
        if lock_r is not None:
            try:
                if lock_r.get(_TICK_LOCK_KEY) == token:
                    lock_r.delete(_TICK_LOCK_KEY)
            except Exception:  # pylint: disable=broad-exception-caught
                pass


def _tick_scheduler_body() -> None:
    for routine in (
        _dispatch_data_flows,
        _propagate_from_collections,
        _reconcile_collection_items,
        _release_scheduled_calls,
        _release_rate_limited_calls,
        _release_retry_calls,
        _release_dependency_wait_calls,
        _release_queued_calls,
        _dispatch_work_items,
        _report_work_item_outcomes,
        _verify_work_items,
        _compact_idle_sessions,
        _reap_idle_terminals,
        _sweep_session_folders,
    ):
        try:
            routine()
        except Exception as e:
            print(f"[scheduler] error in {routine.__name__}: {e} {traceback.format_exc()}")


def _paused_session_ids(session_ids: Any) -> set[int]:
    """Soft-paused sessions among *session_ids* in one query.

    Replaces the per-call ``CallScheduler._session_is_paused`` probe in the
    release passes (one query per parked call per tick).  The snapshot is
    per-routine; ``start_new_taskrun`` re-checks freshness before creating
    a run, so a pause landing mid-tick is still honoured on dispatch.
    Fail-open like the per-call probe.
    """
    ids = {sid for sid in session_ids if sid}
    if not ids:
        return set()
    try:
        from server.models.sessions.session import SessionModel

        return set(
            SessionModel.objects.filter(pk__in=ids, is_paused=True).values_list(
                "pk", flat=True
            )
        )
    except Exception:  # pylint: disable=broad-exception-caught
        return set()


def _dangling_call_pks(calls: Any) -> set[int]:
    """Queued calls whose serialized args reference a deleted AgentTaskCall.

    Collects every ``{"_type": "AgentTaskCall", "pk": N}`` ref across the
    batch and resolves existence in one query (was one exists() per ref per
    call per tick).  A ref with a missing pk counts as dangling, matching
    the old per-ref probe.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall

    refs_by_call: dict[int, set[Any]] = {}

    def _collect(data: Any, out: set) -> None:
        if isinstance(data, dict):
            if data.get("_type") == "AgentTaskCall":
                ref = data.get("pk")
                if isinstance(ref, str) and ref.isdigit():
                    ref = int(ref)
                out.add(ref)
                return
            for value in data.values():
                _collect(value, out)
        elif isinstance(data, (list, tuple)):
            for value in data:
                _collect(value, out)

    all_refs: set[Any] = set()
    for call in calls:
        refs: set[Any] = set()
        _collect(call.carguments_json, refs)
        refs_by_call[call.pk] = refs
        all_refs.update(refs)

    concrete = {ref for ref in all_refs if ref is not None}
    existing = (
        set(
            AgentTaskCall.objects.filter(pk__in=concrete).values_list("pk", flat=True)
        )
        if concrete
        else set()
    )
    return {
        pk
        for pk, refs in refs_by_call.items()
        if refs and (None in refs or not refs.issubset(existing))
    }


def _queue_blocked_call_ids(calls: Any, task_names_by_id: dict) -> set[int]:
    """WAITING_QUEUE calls blocked by session FIFO, batched.

    Equivalent to per-call ``CallScheduler._session_queue_blocked``: an
    ingest-family call is blocked when its session has other live work or
    an older parked ingest call ahead of it.  Two queries for the whole
    batch instead of 2-3 exists() per call.
    """
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.tasks.agent_task_call import AgentTaskCall
    from runtime.tasks.call_scheduler import CallScheduler

    ingest = CallScheduler.INGEST_TURN_TASK_NAMES
    ingest_calls = [
        call
        for call in calls
        if task_names_by_id.get(call.task_definition_id) in ingest
    ]
    if not ingest_calls:
        return set()

    session_ids = {call.session_id for call in ingest_calls} - {None}
    live_sessions = set(
        CallScheduler.exclude_background_waiters(
            AgentTaskCall.objects.filter(session_id__in=session_ids)
            .exclude(status=TaskCallStatus.ENDED)
            .exclude(status_detail=TaskCallStatusDetail.WAITING_QUEUE)
        )
        .values_list("session_id", flat=True)
        .distinct()
    )
    oldest_by_session: dict[Any, tuple] = {}
    for row in (
        AgentTaskCall.objects.filter(
            session_id__in=session_ids,
            status_detail=TaskCallStatusDetail.WAITING_QUEUE,
            task_definition__name__in=ingest,
        )
        .order_by("session_id", "created_at", "pk")
        .values("session_id", "created_at", "pk")
    ):
        oldest_by_session.setdefault(
            row["session_id"], (row["created_at"], row["pk"])
        )

    blocked = set()
    for call in ingest_calls:
        oldest = oldest_by_session.get(call.session_id)
        if call.session_id in live_sessions or (
            oldest is not None and oldest < (call.created_at, call.pk)
        ):
            blocked.add(call.pk)
    return blocked


def _release_queued_calls() -> None:
    """Release WAITING_QUEUE calls — the normal-path fallback for the
    drain-in-``_on_taskcall_ended`` path.

    Catches queue entries left behind when no ending call triggers the drain
    (e.g. a call parked by the session queue strategy in ``session.py`` while
    another turn is still active, whose blocking calls then never end).  The
    per-TaskInstance parallel limit in ``start_new_taskrun`` prevents
    concurrent runs, so a call that cannot start yet (its TI slot is held)
    simply stays queued and is retried on the next tick.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.tasks.call_scheduler import CallScheduler
    from server.tasks.recovery_scheduler import _is_ancient

    # Status-only scan: carguments_json is genuinely read below (dangling-ref
    # check) and the FIFO probe reads task_definition/created_at —
    # everything else (reason texts, scheduling blobs) stays in the DB.
    calls = list(
        AgentTaskCall.objects.filter(
            status_detail=TaskCallStatusDetail.WAITING_QUEUE,
        ).only(
            "pk", "session_id", "task_definition_id", "carguments_json",
            "created_at", "updated_at",
        ).order_by("priority", "created_at")
    )
    if not calls:
        return

    # Bound the pass (oldest/highest-priority first): under a workflow
    # fan-out hundreds of calls can be parked here, and attempting every
    # one — each a contended pick_up lock — stretches the tick body past
    # its lease and piles bodies up.  Remainder retries next tick.
    calls = calls[:_RELEASE_QUEUE_PER_TICK]

    # Batch the per-call probes for the whole scan: paused sessions,
    # dangling arg refs, and session-FIFO blocking each cost one query
    # instead of one per parked call per tick.  The route-capacity memo
    # additionally keeps unchanged blockers from rebuilding the candidate
    # chain for every call sharing a session version this tick.
    paused_ids = _paused_session_ids(call.session_id for call in calls)
    dangling_ids = _dangling_call_pks(calls)
    from server.models.tasks.task_definition import TaskDefinition

    task_names_by_id = dict(
        TaskDefinition.objects.filter(
            pk__in={c.task_definition_id for c in calls if c.task_definition_id}
        ).values_list("pk", "name")
    )
    blocked_ids = _queue_blocked_call_ids(calls, task_names_by_id)
    route_capacity_memo: dict = {}

    for call in calls:
        try:
            # Soft-paused sessions keep their queue parked until resume —
            # start_new_taskrun refines this with a fresh check anyway.
            if call.session_id in paused_ids:
                continue
            # A call whose serialized arguments reference a deleted AgentTaskCall
            # can never create a run (AgentTaskRun.create raises DoesNotExist).
            # Cancel it instead of erroring on every tick.
            if call.pk in dangling_ids:
                if _cancel_dangling_queue_call(call.pk):
                    print(f"[scheduler] cancelled WAITING_QUEUE call {call.pk} — dangling arg reference")
                continue
            # Session FIFO: a parked ingest waits while a live turn or an
            # older parked message is ahead of it — releasing everything at
            # once would run turns concurrently and collide on the Query.
            # Ancient rows are left to the recovery pass (see TURN_DEATH_AGE).
            if call.pk in blocked_ids:
                continue
            if _is_ancient(call.updated_at):
                continue
            CallScheduler.start_new_taskrun(
                call.pk, _route_capacity_memo=route_capacity_memo
            )
        except Exception as e:
            print(f"[scheduler] error releasing queued call {call.pk}: {e} {traceback.format_exc()}")


def _has_dangling_call_refs(json_data: Any) -> bool:
    """Check whether *json_data* contains a ``{"_type": "AgentTaskCall", "pk": N}``
    reference to a call that no longer exists.

    Such a call can never create a run — ``AgentTaskRun.create`` raises
    ``DoesNotExist`` when resolving the reference — so the scheduler cancels it.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall

    if isinstance(json_data, dict):
        if json_data.get("_type") == "AgentTaskCall":
            return not AgentTaskCall.objects.filter(pk=json_data.get("pk")).exists()
        return any(_has_dangling_call_refs(v) for v in json_data.values())
    if isinstance(json_data, (list, tuple)):
        return any(_has_dangling_call_refs(v) for v in json_data)
    return False


def _cancel_dangling_queue_call(call_pk: int) -> bool:
    """Cancel a WAITING_QUEUE call whose args reference a deleted call."""
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.tasks.agent_task_run import AgentTaskRun
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.tasks.call_fsm import TaskCallStateMachine
    from runtime.tasks.call_scheduler import CallScheduler
    from django.utils import timezone

    if not TaskCallStateMachine.transition(
        call_pk, TaskCallStatusDetail.WAITING_QUEUE, TaskCallStatusDetail.ENDED_CANCELLED,
        extra={"ended_at": timezone.now()},
    ):
        return False
    last_run_pk = (
        AgentTaskRun.objects.filter(agent_task_call_id=call_pk)
        .order_by("-pk")
        .values_list("pk", flat=True)
        .first()
    )
    CallScheduler._on_taskcall_ended(
        call_pk, last_run_pk or 0, TaskCallStatusDetail.ENDED_CANCELLED,
    )
    return True


def _release_rate_limited_calls() -> None:
    """
    For each model that now has capacity, release WAITING_RATELIMIT calls in
    FIFO order.  Stops releasing once a model hits its limit again this tick.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.llm_errors import ModelUnavailableError
    from runtime.rate_limiter import RateLimitChecker, RateLimitError
    from runtime.tasks.call_fsm import TaskCallStateMachine
    from runtime.tasks.call_scheduler import CallScheduler
    from runtime.power import battery_gate_blocked

    waiting = (
        AgentTaskCall.objects.filter(
            status_detail=TaskCallStatusDetail.WAITING_RATELIMIT
        )
        # session/session_version are consumed whole by Session() below and
        # arrive via the join; the call's own wide columns stay in the DB.
        .only("pk", "session", "session_version", "updated_at")
        .select_related("session", "session_version")
        .order_by("priority", "created_at")
    )
    blocked_models: set[int] = set()
    from runtime.session.session import Session
    from server.tasks.recovery_scheduler import _is_ancient

    waiting_calls = list(waiting)
    paused_ids = _paused_session_ids(call.session_id for call in waiting_calls)
    # Per-tick memo: calls sharing a session version share one Session
    # construction + aimodel resolution (and the capacity memo below keeps
    # start_new_taskrun from rebuilding the route chain per call).
    session_by_version: dict[Any, tuple[Any, Any]] = {}
    route_capacity_memo: dict = {}

    for call in waiting_calls:
        try:
            # Soft-paused sessions keep rate-limited calls parked until resume.
            if call.session_id in paused_ids:
                continue
            # Ancient parked turns are left to the recovery pass, which fails
            # them instead of resuming day-old context (see TURN_DEATH_AGE).
            if _is_ancient(call.updated_at):
                continue
            cached = session_by_version.get(call.session_version_id)
            if cached is None:
                session = Session(
                    session_model=call.session,
                    pinned_session_version=call.session_version,
                )
                aimodel = session.aimodel
                session_by_version[call.session_version_id] = (session, aimodel)
            else:
                session, aimodel = cached
            if aimodel is None or aimodel.pk in blocked_models:
                continue
            # Low-battery pause: keep the call parked until power recovers.
            if battery_gate_blocked(aimodel)[0]:
                blocked_models.add(aimodel.pk)
                continue
            try:
                RateLimitChecker.check(aimodel, session=session)
            except ModelUnavailableError as e:
                # Known-bad model (404/revoked key): release the parked call so
                # it fails with the recorded reason instead of waiting forever.
                print(f"{aimodel} is unavailable: {e}")
            except RateLimitError as e:
                print(f"{aimodel} is rate limited" ,e )
                blocked_models.add(aimodel.pk)
                continue

            if TaskCallStateMachine.release_rate_limit(call.pk):
                CallScheduler.start_new_taskrun(
                    call.pk, _route_capacity_memo=route_capacity_memo
                )

        except Exception as e:
            print(f"[scheduler] error releasing rate-limited call {call.pk}: {e}")


def _release_retry_calls() -> None:
    """Release WAITING_RETRY calls whose dont_start_before has passed."""
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from runtime.tasks.call_fsm import TaskCallStateMachine
    from runtime.tasks.call_scheduler import CallScheduler

    due = list(AgentTaskCall.objects.filter(
        status_detail=TaskCallStatusDetail.WAITING_RETRY,
        dont_start_before__lte=timezone.now(),
    ).only("pk", "session_id", "updated_at").order_by("priority", "dont_start_before"))
    from server.tasks.recovery_scheduler import _is_ancient

    paused_ids = _paused_session_ids(call.session_id for call in due)
    for call in due:
        try:
            # Soft-paused sessions keep retries parked until resume.
            if call.session_id in paused_ids:
                continue
            # Ancient retries are left to the recovery pass, which fails them
            # instead of replaying day-old context (see TURN_DEATH_AGE).
            if _is_ancient(call.updated_at):
                continue
            if TaskCallStateMachine.enter_dependency_wait(call.pk):
                if AgentTaskCall.objects.get(pk=call.pk).taskcall_arg_references.exclude(status=TaskCallStatus.ENDED).exists():
                    continue  # Still waiting for dependencies
                CallScheduler.on_all_arg_reference_tasks_ended(call.pk)
        except Exception as e:
            print(f"[scheduler] error releasing retry call {call.pk}: {e}")


def _release_dependency_wait_calls() -> None:
    """Recheck WAITING_DEPENDENCY calls whose references may have ended.

    Dependency resumption is event-driven (a reference ending notifies its
    direct dependents), but a dependent whose *transitive* references are
    still running — e.g. workflow_collect gated on a nested workflow's
    step calls — is not a direct dependent of those steps, so nothing
    re-triggers it when they finally end.  The deep gate in
    ``on_all_arg_reference_tasks_ended`` parks it in WAITING_DEPENDENCY;
    this bounded periodic recheck (oldest first; resumed calls leave the
    state) is what eventually dispatches it.  It also covers events missed
    by races between reference registration and reference completion.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.tasks.call_scheduler import CallScheduler

    waiting = list(
        AgentTaskCall.objects.filter(
            status_detail=TaskCallStatusDetail.WAITING_DEPENDENCY
        )
        .only("pk")
        .order_by("pk")[:100]
    )
    for call in waiting:
        try:
            CallScheduler._wait_if_refs_pending(call.pk)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[scheduler] error rechecking dependencies for call {call.pk}: {e}")


def _release_scheduled_calls() -> None:
    """Dispatch NEW calls whose dont_start_before has now passed."""
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.tasks.call_scheduler import CallScheduler

    due = list(AgentTaskCall.objects.filter(
        status_detail=TaskCallStatusDetail.NEW,
        dont_start_before__lte=timezone.now(),
    ).only("pk", "session_id", "updated_at").order_by("priority", "dont_start_before"))
    from server.tasks.recovery_scheduler import _is_ancient

    paused_ids = _paused_session_ids(call.session_id for call in due)
    for call in due:
        try:
            # Soft-paused sessions keep scheduled calls parked until resume.
            if call.session_id in paused_ids:
                continue
            # Ancient scheduled calls are left to the recovery pass, which
            # cancels them instead of dispatching day-old work.
            if _is_ancient(call.updated_at):
                continue
            from server.tasks.task_dispatcher import celery_delay

            celery_delay(CallScheduler._apply_async, call.pk)
        except Exception as e:
            print(f"[scheduler] error dispatching scheduled call {call.pk}: {e}")


def _check_agent_pattern(call_agent_name: str, pattern: str) -> bool:
    """Check if a call's agent name matches a pattern.
    
    Supports:
    - Exact match: ``"agentFoo"``
    - Glob: ``"some*"``, ``*bar``, ``*middle*``
    - ``"*"`` — matches everything
    """
    if pattern == "*":
        return True
    if "*" in pattern:
        import fnmatch
        return fnmatch.fnmatch(call_agent_name, pattern)
    return call_agent_name == pattern


def _matches_data_flow_source(call, source_def):
    """Check whether *call* matches a single source definition.

    Source definitions (from a DataCollection's ``sources`` JSON) can be:
    - ``{"type": "query", "project": ..., "agent": ..., "session": ..., "function": ...}``
    - ``{"type": "stream", "stream": "..."}`` — matched via *call*'s pipe-output history
      (legacy; will be replaced by ``CollectionItem`` propagation)
    """
    source_type = source_def.get("type", "query")

    if source_type == "query":
        project_name = source_def.get("project") or ""
        agent_patterns = source_def.get("agent", [])
        if isinstance(agent_patterns, str):
            agent_patterns = [agent_patterns]
        session_patterns = source_def.get("session", [])
        if isinstance(session_patterns, str):
            session_patterns = [session_patterns]
        function_patterns = source_def.get("function", [])
        if isinstance(function_patterns, str):
            function_patterns = [function_patterns]

        # Resolve the call's properties for matching
        try:
            call_agent_name = call.task_instance.task_definition_version.task_definition.parent_agent.name if call.task_instance and call.task_instance.task_definition_version and call.task_instance.task_definition_version.task_definition and call.task_instance.task_definition_version.task_definition.parent_agent else ""
            call_session_name = call.session.name if call.session else ""
            call_function_name = call.task_instance.task_definition_version.task_definition.name if call.task_instance and call.task_instance.task_definition_version and call.task_instance.task_definition_version.task_definition else ""
            call_project_name = call.session_version.agent.parent_project.name if call.session_version and call.session_version.agent and call.session_version.agent.parent_project else ""
        except Exception:
            return False

        # Project (if specified)
        if project_name and project_name != call_project_name:
            return False

        # Agent (if specified — at least one pattern must match)
        if agent_patterns:
            if not any(_check_agent_pattern(call_agent_name, p) for p in agent_patterns):
                return False

        # Session (if specified)
        if session_patterns:
            if not any(_check_agent_pattern(call_session_name, p) for p in session_patterns):
                return False

        # Function (if specified)
        if function_patterns:
            if not any(_check_agent_pattern(call_function_name, p) for p in function_patterns):
                return False

        return True

    if source_type == "stream":
        # Stream sources are handled by _propagate_from_collections,
        # which matches items by collection name.
        return False

    if source_type == "set":
        # For set sources we rely on CollectionItem propagation
        # (handled in _propagate_from_collections).
        return False

    return False


def _call_project_id(call):
    """Return the project owning a source call, if it has one."""
    session = getattr(call, "session", None)
    project_id = getattr(session, "parent_project_id", None) if session is not None else None
    if project_id is not None:
        return project_id
    session_version = getattr(call, "session_version", None)
    agent = getattr(session_version, "agent", None) if session_version is not None else None
    return getattr(agent, "parent_project_id", None) if agent is not None else None


def _dispatch_processor(flow, call, source_item=None):
    """Execute one data-flow processor for a source call.

    Creates a new ``CollectionItem`` in the target stream/set.

    When *source_item* is provided (propagation from another collection),
    the new item is linked to it via ``source_item`` FK for cascade deletion.

    Returns the ``member`` string of the created/updated item, or ``None``
    if the processor returned None (item filtered out).
    """
    from server.models.collections import CollectionItem
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.tasks.task_instance import TaskInstance
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel
    from runtime.session.session import Session

    processor = flow.processor
    if not processor or not isinstance(processor, dict):
        return

    agent_name = processor.get("agent", "")
    function_name = processor.get("function", "")
    session_template = processor.get("session", "") or flow.name
    if not agent_name or not function_name:
        return

    agent = _collection_agent(flow, agent_name)
    if not agent:
        print(f"[dataflow] agent '{agent_name}' not found for flow '{flow.name}'")
        return
    tdv = _collection_task(agent, function_name)
    if not tdv or not tdv.latest_task_version:
        print(f"[dataflow] task '{function_name}' not found for flow '{flow.name}'")
        return

    source_task = getattr(getattr(call, "task_instance", None), "task_definition_version", None)
    source_definition = getattr(source_task, "task_definition", None)
    source_agent = getattr(source_definition, "parent_agent", None)
    session_name = session_template.format(
        source_agent=getattr(source_agent, "name", ""),
        source_session=call.session.name if call.session else "",
        source_function=getattr(source_definition, "name", ""),
    ) if "{" in session_template else session_template

    session_model, _ = SessionModel.objects.get_or_create(
        name=session_name,
        parent_project=flow.parent_project,
    )
    if session_model.latest_session_version_id:
        session_version = session_model.latest_session_version
    else:
        session_version = SessionVersionModel.objects.create(
            session=session_model,
            agent=agent,
            pinned_agent_version=agent.latest_agent_version,
        )
        session_model.atomic_update(
            latest_session_version=session_version,
        )
    session_obj = Session(session_model=session_model, pinned_session_version=session_version)

    pre_member = _extract_member(flow, None, call)
    score = _extract_score(flow, None, call)
    CollectionItem.objects.update_or_create(
        collection=flow,
        member=pre_member,
        defaults={
            "score": score,
            "value": call.carguments_json,
            "dispatch_source_call": call,
        },
    )

    src_ti = call.task_instance
    task_instance = TaskInstance.get_or_create(
        task_definition=tdv.latest_task_version,
        session_version=session_version,
        requires_approval=src_ti.requires_approval if src_ti else False,
        max_subtask_errors=src_ti.max_subtask_errors if src_ti else 0,
        max_subtask_error_rate=src_ti.max_subtask_error_rate if src_ti else 0,
        limit_subtask_parallel_runs=src_ti.limit_subtask_parallel_runs if src_ti else 0,
        limit_per_instance_parallel_runs=src_ti.limit_per_instance_parallel_runs if src_ti else 1,
        max_retries=0,
        retry_delay=src_ti.retry_delay if src_ti else 10,
        retry_requires_approval=src_ti.retry_requires_approval if src_ti else True,
    )
    processor_call = AgentTaskCall.create(
        task_instance=task_instance,
        kwargs=call.carguments_json,
    )
    processor_call.apply_async()

    from server.models.enums.task_enums import TaskCallStatusDetail, TaskRunStatus

    processor_call.refresh_from_db()
    completed_run = getattr(processor_call, "taskcall_result_run", None)
    if completed_run is None or completed_run.status != TaskRunStatus.SUCCESS:
        completed_run = processor_call.related_agent_task_runs.filter(
            status=TaskRunStatus.SUCCESS
        ).first() if processor_call.status_detail == TaskCallStatusDetail.ENDED_SUCCESS else None

    member = pre_member
    if completed_run is not None:
        processor_result = completed_run.result_json
        if processor_result is None:
            CollectionItem.objects.filter(
                collection=flow, member=pre_member, dispatch_source_call=call,
            ).delete()
            return None
        member = _extract_member(flow, processor_call, call, processor_result)
        score = _extract_score(flow, processor_call, call, processor_result)
        if member != pre_member:
            CollectionItem.objects.filter(
                collection=flow, member=pre_member, dispatch_source_call=call,
            ).delete()

    defaults: dict = {
        "source_call": processor_call,
        "dispatch_source_call": call,
        "score": score,
        "value": completed_run.result_json if completed_run is not None else call.carguments_json,
        "reconciled_at": timezone.now() if completed_run is not None else None,
    }
    if source_item is not None:
        defaults["source_item"] = source_item
    CollectionItem.objects.update_or_create(
        collection=flow,
        member=member,
        defaults=defaults,
    )
    return member


_DATAFLOW_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_DATAFLOW_UNARY_OPERATORS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_dataflow_expression(expression, item):
    """Evaluate the small, non-executable expression subset used by sets."""
    if not isinstance(expression, str) or len(expression) > 1024:
        raise ValueError("expression must be at most 1024 characters")
    tree = ast.parse(expression, mode="eval")
    if sum(1 for _ in ast.walk(tree)) > 64:
        raise ValueError("expression is too complex")

    def evaluate(node):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, int, float, bool, type(None))):
                return node.value
            raise ValueError("unsupported constant")
        if isinstance(node, ast.Name) and node.id == "item":
            return item
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise ValueError("private attributes are not allowed")
            return getattr(evaluate(node.value), node.attr)
        if isinstance(node, ast.Subscript):
            return evaluate(node.value)[evaluate(node.slice)]
        if isinstance(node, ast.Call) and not node.keywords:
            args = [evaluate(arg) for arg in node.args]
            if isinstance(node.func, ast.Name) and node.func.id in ("str", "int", "float"):
                if len(args) != 1:
                    raise ValueError("scalar conversions take one argument")
                return {"str": str, "int": int, "float": float}[node.func.id](args[0])
            if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                target = evaluate(node.func.value)
                if isinstance(target, dict) and 1 <= len(args) <= 2:
                    return target.get(*args)
            raise ValueError("function calls are not allowed")
        if isinstance(node, ast.BinOp) and type(node.op) in _DATAFLOW_BINARY_OPERATORS:
            return _DATAFLOW_BINARY_OPERATORS[type(node.op)](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _DATAFLOW_UNARY_OPERATORS:
            return _DATAFLOW_UNARY_OPERATORS[type(node.op)](evaluate(node.operand))
        raise ValueError(f"unsupported expression: {type(node).__name__}")

    return evaluate(tree.body)


def _extract_member(flow, processor_call, source_call, processor_result=None):
    """Extract the collection-item ``member`` value."""
    if flow.collection_type == "stream":
        # Auto: hash(content + timestamp)
        import hashlib
        raw = f"{source_call.pk}{source_call.created_at}"
        return hashlib.sha256(raw.encode()).hexdigest()[:32]
    # set: user-defined lambda
    expr = flow.member_field.strip()
    if not expr:
        return str(source_call.pk)
    try:
        item = processor_result if processor_result is not None else source_call.carguments_json
        result = _eval_dataflow_expression(expr, item)
        return str(result)
    except Exception as ex:
        print(f"[dataflow] member_field eval error for '{flow.name}': {ex}")
        return str(source_call.pk)


def _extract_score(flow, processor_call, source_call, processor_result=None):
    """Extract the collection-item ``score`` value."""
    if flow.collection_type == "stream":
        # Auto: timestamp
        from django.utils import timezone
        return timezone.now().timestamp()
    # set: user-defined lambda
    expr = flow.score_field.strip()
    if not expr:
        from django.utils import timezone
        return timezone.now().timestamp()
    try:
        item = processor_result if processor_result is not None else source_call.carguments_json
        result = _eval_dataflow_expression(expr, item)
        return float(result)
    except Exception as ex:
        print(f"[dataflow] score_field eval error for '{flow.name}': {ex}")
        from django.utils import timezone
        return timezone.now().timestamp()


def _collection_agent(collection, name):
    """Resolve a collection processor agent in its project, then globally."""
    from server.models.agents.agent import AgentModel

    agents = AgentModel.objects.filter(name=name)
    if collection.parent_project_id:
        return (
            agents.filter(parent_project_id=collection.parent_project_id).first()
            or agents.filter(parent_project__isnull=True).first()
        )
    return agents.filter(parent_project__isnull=True).first()


def _collection_task(agent, name):
    """Resolve a collection processor task for *agent*.

    A processor is either defined directly on the agent (scripts) or pulled in
    through the agent's ``tasks:`` patterns, which expand to agent-defined,
    inherited and global task versions (``task_versions`` M2M).  Prefer the
    agent's own definition, then fall back to the resolved task set so a
    processor such as ``report.parse`` can live in a shared global group.
    """
    from server.models.tasks.task_definition import TaskDefinition

    if agent is None:
        return None
    own = TaskDefinition.objects.filter(name=name, parent_agent=agent).first()
    if own is not None:
        return own
    version = agent.latest_agent_version
    if version is not None:
        tdv = (
            version.tasks()
            .filter(task_definition__name=name)
            .select_related("task_definition")
            .first()
        )
        if tdv is not None:
            return tdv.task_definition
    return None


def _trigger_on_removed(collection, source_calls):
    """Dispatch the ``on_removed`` handler for removed items."""
    from server.models.tasks.task_instance import TaskInstance
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.sessions.session import SessionModel

    on_removed_cfg = collection.on_removed
    if not on_removed_cfg or not isinstance(on_removed_cfg, dict):
        return

    agent_name = on_removed_cfg.get("agent", "")
    function_name = on_removed_cfg.get("function", "")
    session_name = on_removed_cfg.get("session", "") or collection.name

    if not agent_name or not function_name:
        return

    agent = _collection_agent(collection, agent_name)
    if not agent:
        print(f"[dataflow] on_removed agent '{agent_name}' not found")
        return

    tdv = _collection_task(agent, function_name)
    if not tdv or not tdv.latest_task_version:
        print(f"[dataflow] on_removed task '{function_name}' not found")
        return

    from server.models.sessions.session_version import SessionVersionModel

    session_model, _ = SessionModel.objects.get_or_create(
        name=session_name, parent_project=collection.parent_project
    )
    if not session_model.latest_session_version_id:
        sv = SessionVersionModel.objects.create(
            session=session_model,
            agent=agent,
            pinned_agent_version=agent.latest_agent_version if agent.latest_agent_version else None,
        )
        SessionModel.objects.filter(pk=session_model.pk).update(latest_session_version=sv)

    session_version = session_model.latest_session_version

    for call in source_calls:
        src_ti = call.task_instance
        ti = TaskInstance.get_or_create(
            task_definition=tdv.latest_task_version,
            session_version=session_version,
            requires_approval=src_ti.requires_approval if src_ti else False,
            max_subtask_errors=src_ti.max_subtask_errors if src_ti else 0,
            max_subtask_error_rate=src_ti.max_subtask_error_rate if src_ti else 0,
            limit_subtask_parallel_runs=src_ti.limit_subtask_parallel_runs if src_ti else 0,
            limit_per_instance_parallel_runs=src_ti.limit_per_instance_parallel_runs if src_ti else 1,
            max_retries=src_ti.max_retries if src_ti else 0,
            retry_delay=src_ti.retry_delay if src_ti else 10,
            retry_requires_approval=src_ti.retry_requires_approval if src_ti else True,
        )
        oc = AgentTaskCall.create(
            task_instance=ti,
            kwargs=call.carguments_json,
        )
        oc.apply_async()


def _throttled(key: str, seconds: int) -> bool:
    """True when *key* was already claimed within *seconds* (skip this tick).

    Mirrors the session-folder sweep pattern.  Fail-open: a cache outage
    runs the routine rather than silently disabling it.
    """
    try:
        from django.core.cache import cache

        return not cache.add(key, 1, seconds)
    except Exception:  # pylint: disable=broad-exception-caught
        return False


# Per-flow watermark into ``AgentTaskCall`` pk space (see _dispatch_data_flows).
_DATA_FLOW_WATERMARK_PREFIX = "agentone:data-flow-watermark:"
_DATA_FLOW_LEASE_KEY = "agentone:data-flow-lease"
_DATA_FLOW_LEASE_SECONDS = 8
_DATA_FLOW_BATCH = 500


def _dispatch_data_flows() -> None:
    """Dispatch new source items to active data flows (streams and sets).

    For each active ``DataCollection``, finds recently completed
    ``AgentTaskCall`` records matching the flow's query-type sources,
    then runs the processor task and stores the result as a
    ``CollectionItem``.

    Dedup is handled by checking whether a ``CollectionItem`` with the
    same ``(collection, member)`` already exists — the member is derived
    from the source call's PK and timestamp, so each source call produces
    exactly one downstream item.

    Scanning is watermark-based (per flow, in Redis): each tick only
    fetches ``ENDED_SUCCESS`` calls newer than the flow's watermark —
    typically a handful — instead of re-materialising the latest 500 wide
    rows every 10s.  The watermark advances past every examined call
    except that it stops just before the first matching call that is
    still pending dispatch (the one-per-tick throttle below), so pending
    backlog is never skipped.  A new flow (or a lost watermark) initialises
    to ``latest_pk - batch`` — the same recent window the old latest-500
    scan used — and the CollectionItem dedup checks make any re-scan safe.
    A short cache lease prevents overlapping ticks from racing the same
    batch.
    """
    from django.core.cache import cache
    from django.db.models import Max

    from server.models.collections import DataCollection, CollectionItem
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail

    # Cheap gate first: with no query-sourcing flow active there is no
    # scan at all (previously the 500-row fetch ran unconditionally).
    flows = []
    for flow in DataCollection.objects.filter(is_active=True):
        sources = flow.sources
        if sources and any(s.get("type", "query") == "query" for s in sources):
            flows.append((flow, sources))
    if not flows:
        return

    try:
        if not cache.add(_DATA_FLOW_LEASE_KEY, 1, _DATA_FLOW_LEASE_SECONDS):
            return  # another tick is mid-scan; the next one retries
    except Exception:  # pylint: disable=broad-exception-caught
        pass  # fail open — dedup checks keep re-dispatch safe

    try:
        return _dispatch_data_flows_locked(cache, flows)
    finally:
        try:
            cache.delete(_DATA_FLOW_LEASE_KEY)
        except Exception:  # pylint: disable=broad-exception-caught
            pass


def _dispatch_data_flows_locked(cache, flows) -> None:
    """Watermark scan body for _dispatch_data_flows (lease held by caller)."""
    from django.db.models import Max

    from server.models.collections import CollectionItem
    from server.models.tasks.agent_task_call import AgentTaskCall
    from server.models.enums.task_enums import TaskCallStatusDetail

    latest_pk = (
        AgentTaskCall.objects.filter(
            status_detail=TaskCallStatusDetail.ENDED_SUCCESS
        ).aggregate(pk=Max("pk"))["pk"]
        or 0
    )

    for flow, flow_sources in flows:
        wm_key = f"{_DATA_FLOW_WATERMARK_PREFIX}{flow.pk}"
        try:
            watermark = cache.get(wm_key)
        except Exception:  # pylint: disable=broad-exception-caught
            watermark = None
        if watermark is None:
            watermark = max(0, latest_pk - _DATA_FLOW_BATCH)
            cache.set(wm_key, watermark, timeout=None)

        calls = list(
            AgentTaskCall.objects.filter(
                status_detail=TaskCallStatusDetail.ENDED_SUCCESS,
                pk__gt=watermark,
            ).select_related(
                "session",
                "task_instance__task_definition_version__task_definition__parent_agent",
                "session_version__agent__parent_project",
            ).order_by("pk")[:_DATA_FLOW_BATCH]
        )
        if not calls:
            continue

        # Everything up to the last examined call is settled, unless the
        # per-tick dispatch throttle leaves a matching call pending.
        settled_up_to = calls[-1].pk
        dispatched = False
        for call in calls:
            if flow.parent_project_id and _call_project_id(call) != flow.parent_project_id:
                continue
            if not any(_matches_data_flow_source(call, s) for s in flow_sources):
                continue
            if CollectionItem.objects.filter(collection=flow, dispatch_source_call=call).exists():
                continue  # Already dispatched
            member = _extract_member(flow, None, call)
            if CollectionItem.objects.filter(collection=flow, member=member).exists():
                continue  # Already dispatched (legacy token)
            if dispatched:
                # One fresh dispatch per flow per tick (conservative
                # throttling — drains catch-up backlogs over several ticks
                # instead of flooding processors after downtime).  This
                # call stays pending: stop the watermark before it.
                settled_up_to = call.pk - 1
                break
            _dispatch_processor(flow, call)
            dispatched = True

        if settled_up_to > watermark:
            cache.set(wm_key, settled_up_to, timeout=None)


def _propagate_from_collections(collection: Any = None) -> None:
    """Propagate new ``CollectionItem`` additions to derived data flows.

    When a stream/set adds an item, any flow that sources from that
    collection should run its processor and create/update a downstream item.
    The downstream item is linked via ``source_item`` FK for cascade deletion.

    Parameters
    ----------
    collection : DataCollection or None
        If provided, only propagate from this specific collection's items.
        If None (the default), propagate from all recent items across all
        collections (called on every scheduler tick).
    """

    import datetime
    from server.models.collections import DataCollection, CollectionItem

    # Recent items (last 2 ticks = 20s window)
    threshold = timezone.now() - datetime.timedelta(seconds=30)
    recent_items = list(
        CollectionItem.objects.filter(created_at__gte=threshold)
        .select_related("collection", "source_call")
        .order_by("-created_at")[:100]
    )
    if not recent_items:
        return

    # Process oldest items first so downstream items are created in order.
    recent_items.reverse()

    # Fetch all active flows that source from a stream or set
    # (we do this in Python to work around MySQL JSON query limits)
    if collection is not None:
        all_flows = [collection]
    else:
        all_flows = list(DataCollection.objects.filter(is_active=True))
    if not all_flows:
        return

    # Resolve each distinct (source name, project scope) once per tick —
    # previously resolve_in_scope ran a DB query per (item × flow × source).
    resolved_pk_by_key: dict[tuple[str, int | None], int | None] = {}

    def _resolve_pk(source_name: str, flow: Any) -> int | None:
        key = (source_name, flow.parent_project_id)
        if key not in resolved_pk_by_key:
            try:
                resolved_pk_by_key[key] = DataCollection.resolve_in_scope(
                    source_name, flow.parent_project
                ).pk
            except DataCollection.DoesNotExist:
                resolved_pk_by_key[key] = None
        return resolved_pk_by_key[key]

    for item in recent_items:
        for flow in all_flows:
            for source_def in flow.sources:
                src_type = source_def.get("type", "query")
                source_name = source_def.get(src_type, "") if src_type in ("stream", "set") else ""
                if not source_name:
                    continue
                if _resolve_pk(source_name, flow) != item.collection_id:
                    continue
                if flow.parent_project_id and item.collection.parent_project_id != flow.parent_project_id:
                    continue
                if src_type in ("stream", "set"):
                    if item.source_call:
                        if CollectionItem.objects.filter(collection=flow, source_item=item).exists():
                            break
                        _dispatch_processor(flow, item.source_call, source_item=item)
                    break


def _reconcile_collection_items(collection: Any = None) -> None:
    """Apply processor results to items created asynchronously.

    For items whose ``source_call`` (processor call) has reached a terminal
    state but whose ``reconciled_at`` is still null, derive the final
    ``member`` / ``score`` / ``value`` from the processor result (sets) or
    store the result (streams).  Handles the async (production) path where
    ``_dispatch_processor`` could not know the result at dispatch time.
    """
    from server.models.collections import DataCollection, CollectionItem
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail, TaskRunStatus
    from server.tasks.reprocess_collection import _cascade_deletion

    qs = CollectionItem.objects.filter(
        reconciled_at__isnull=True,
        source_call__isnull=False,
    ).select_related("collection", "source_call", "dispatch_source_call")
    if collection is not None:
        qs = qs.filter(collection=collection)
    # Bound the work per tick.
    items = list(qs.order_by("-pk")[:200])
    if not items:
        return

    # Batch 1: the SUCCESS result run for every processor call in the batch
    # (was one fallback query per item whose pinned result run was absent
    # or not SUCCESS).  First-by-pk per call, matching .first() semantics.
    from server.models.tasks.agent_task_run import AgentTaskRun

    success_run_by_call: dict[int, Any] = {}
    for run in AgentTaskRun.objects.filter(
        agent_task_call_id__in=[i.source_call_id for i in items if i.source_call_id],
        status=TaskRunStatus.SUCCESS,
    ).only("pk", "agent_task_call", "result_json").order_by("pk"):
        success_run_by_call.setdefault(run.agent_task_call_id, run)

    # Phase 1: classify items; streams apply immediately, sets defer to the
    # batched existing-member lookup below.
    set_entries = []  # (item, flow, processor_call, processor_result, member, score)
    for item in items:
        flow = item.collection
        processor_call = item.source_call
        if processor_call is None:
            item.reconciled_at = timezone.now()
            item.save(update_fields=["reconciled_at", "updated_at"])
            continue
        sd = processor_call.status_detail
        if sd not in (
            TaskCallStatusDetail.ENDED_SUCCESS,
            TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION,
            TaskCallStatusDetail.ENDED_CANCELLED,
            TaskCallStatusDetail.ENDED_STOPPED,
            TaskCallStatusDetail.ENDED_FAILURE_LOGIC,
        ):
            # Not terminal yet.
            continue
        if sd != TaskCallStatusDetail.ENDED_SUCCESS:
            item.reconciled_at = timezone.now()
            item.save(update_fields=["reconciled_at", "updated_at"])
            continue

        result_run = getattr(processor_call, "taskcall_result_run", None)
        if result_run is None or result_run.status != TaskRunStatus.SUCCESS:
            result_run = success_run_by_call.get(processor_call.pk)
        processor_result = result_run.result_json if result_run is not None else None

        if processor_result is None:
            # Filtered out: remove the item and cascade downstream.
            _cascade_deletion([item])
            _trigger_on_removed(flow, [processor_call])
            item.delete()
            continue

        source_call = item.dispatch_source_call
        if flow.collection_type == "set":
            target_member = _extract_member(flow, processor_call, source_call, processor_result)
            target_score = _extract_score(flow, processor_call, source_call, processor_result)
            set_entries.append(
                (item, flow, processor_call, processor_result, target_member, target_score)
            )
            continue
        item.value = processor_result
        item.source_call = processor_call
        item.reconciled_at = timezone.now()
        item.save()

    if not set_entries:
        return

    # Batch 2: existing items colliding with a set member rename — one query
    # for the whole batch (was one exists/first query per renamed item).
    existing_by_key: dict[tuple[int, str], Any] = {}
    for existing in CollectionItem.objects.filter(
        collection_id__in={flow.pk for _, flow, *_ in set_entries},
        member__in={entry[4] for entry in set_entries},
    ).exclude(pk__in=[entry[0].pk for entry in set_entries]):
        existing_by_key.setdefault((existing.collection_id, existing.member), existing)

    # Phase 2: apply set entries in batch order.
    for item, flow, processor_call, processor_result, target_member, target_score in set_entries:
        if target_member != item.member:
            existing = existing_by_key.get((flow.pk, target_member))
            if existing is not None:
                existing.score = target_score
                existing.value = processor_result
                existing.source_call = processor_call
                existing.dispatch_source_call = item.dispatch_source_call
                existing.source_item = item.source_item
                existing.reconciled_at = timezone.now()
                existing.save()
                _cascade_deletion([item])
                item.delete()
                continue
            item.member = target_member
        item.score = target_score
        item.value = processor_result
        item.source_call = processor_call
        item.reconciled_at = timezone.now()
        item.save()


# ---------------------------------------------------------------------------
# Work items — the durable long-term task layer (docs/work-items.md §7)
#
# These routines are the *only* operator of WorkItemStateMachine.  No ATC/Run
# FSM code may write WorkItem.status: the arrow between the two lifecycles
# points one way, and the tick observes a terminal ATC to report in.
#
# They also must never call _is_ancient.  A 24h turn-death guard is right for a
# turn and fatal for a backlog — a work item may legitimately sit in `ready`
# for a month.
# ---------------------------------------------------------------------------

#: Ready items considered per tick.  Bounds the work one tick can do when a
#: large backlog is promoted at once.
WORKITEM_DISPATCH_LIMIT = 20


def _dispatch_work_items() -> None:
    """Dispatch ``ready`` work items to their assigned agent.

    Idempotent by construction: an item is only selected while its ``root_task``
    is unset *and* it is still ``ready``, and the transition to ``in_progress``
    is atomic, so two concurrent ticks cannot both claim it.  Running this
    every 10s is safe.
    """
    from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole, MessageType
    from server.models.enums.session_enums import SessionType
    from server.models.message import Message
    from server.models.workitems.enums import WorkItemStatus
    from server.models.workitems.work_item import WorkItem
    from runtime.session.session import Session
    from runtime.workitems.workitem_fsm import WorkItemStateMachine

    candidates = (
        WorkItem.objects.filter(status=WorkItemStatus.READY, root_task__isnull=True)
        .order_by("-priority", "created_at")[:WORKITEM_DISPATCH_LIMIT]
    )

    for item in candidates:
        try:
            # An unassigned item is blocked, never dispatched.  Guessing an agent
            # here would run work the user never routed.
            if not item.assigned_agent_id:
                WorkItemStateMachine.mark_blocked(
                    item.pk, "no agent assigned — set assigned_agent before it can run"
                )
                continue

            agent_version = item.assigned_agent.get_runtime().get_version_model()
            if not agent_version:
                WorkItemStateMachine.mark_blocked(
                    item.pk, f"agent {item.assigned_agent.name} has no version model"
                )
                continue

            # "workitem:{pk}" is globally unique by construction, which keeps
            # the executor session immune to the name-scoping pitfalls of
            # human-chosen session names (docs/work-items.md §4).
            child_sv = agent_version.get_or_create_session(
                name=f"workitem:{item.pk}",
                display_name=f"Work item #{item.pk}: {item.title}"[:255],
                description=(item.body or "")[:255],
                session_type=SessionType.SUBSESSION,
                group_key="workitem:execute",
            )
            executor = Session(
                session_model=child_sv.session, pinned_session_version=child_sv
            )

            # Claim the item before dispatching.  If the claim loses a race, do
            # not dispatch — the winner owns this turn.
            if not WorkItemStateMachine.start_dispatch(
                item.pk,
                executor_session=executor.model,
                dispatch_count=item.dispatch_count + 1,
            ):
                continue

            prompt = item.body or item.title
            executor.reset_unattended_turn_count()
            executor.reset_turn_count()
            version = executor.get_version_model()
            message = Message.objects.create(
                role=MessageRole.USER,
                message_type=MessageType.USER_CHAT,
                session=version.session,
                session_version=version,
                prev_message=executor.get_last_message(),
            )
            message.add_part(
                type=MessagePartType.MESSAGE,
                content_type=MessageContentType.TEXT,
                content=prompt,
            )
            # Two-phase write (see Message.save): publish only now parts exist.
            message.publish("create")

            # Dispatch process_turn directly rather than going through
            # ingest_user_message, for two reasons:
            #
            #  1. It yields the turn's own ATC, which is the row whose ENDED
            #     state marks the whole turn.  The ingest call ends the moment
            #     the message is stored and would report a finished item
            #     before the agent did anything.
            #  2. add_user_message() would apply the session queue strategy,
            #     which parks a message behind a live turn.  The executor
            #     session belongs to exactly one work item, so there is nothing
            #     to serialise against.
            turn_task = executor.get_task("process_turn")
            if turn_task is None:
                raise RuntimeError(
                    f"agent {item.assigned_agent.name} cannot run process_turn "
                    "(missing from its tasks list)"
                )
            turn_call = turn_task.delay(message=message)
            WorkItemStateMachine.attach_root_task(item.pk, turn_call.pk)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(
                f"[scheduler] error dispatching work item {item.pk}: {e} "
                f"{traceback.format_exc()}"
            )
            WorkItemStateMachine.mark_blocked(item.pk, f"dispatch failed: {e}")


#: Terminal-outcome reports processed per tick (see _report_work_item_outcomes).
_WORKITEM_OUTCOME_LIMIT = 100


def _report_work_item_outcomes() -> None:
    """Observe finished dispatches and move items to review or blocked.

    Cannot fire twice for one dispatch: the item must be ``in_progress`` and
    its ``root_task`` must be terminal, and every branch ends in a state the
    next tick no longer selects.
    """
    from server.models.enums.task_enums import TaskCallStatus
    from server.models.workitems.enums import WorkItemStatus
    from server.models.workitems.work_item import WorkItem

    # Status-only probe: outcome routing reads root_task.status(_detail) and
    # requires_verification; the verifier re-queries by root pk itself.
    # Filter to terminal root tasks in SQL (the loop's own gate) and bound
    # the scan: reported items transition out of IN_PROGRESS, so a LIMIT
    # drains deterministically instead of scanning every in-flight item
    # (non-terminal ones would otherwise fill the window every tick).
    for item in WorkItem.objects.filter(
        status=WorkItemStatus.IN_PROGRESS, root_task__status=TaskCallStatus.ENDED
    ).only(
        "pk", "requires_verification", "root_task__status", "root_task__status_detail"
    ).order_by("pk")[:_WORKITEM_OUTCOME_LIMIT]:
        try:
            if not item.root_task_id:
                # The dispatch claimed the item but died before recording its
                # turn; nothing to observe.  Only an executor-less item can
                # stall here, and it was already failed into `blocked`.
                continue
            if not item.root_task or item.root_task.status != TaskCallStatus.ENDED:
                continue
            _report_outcome(item)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(
                f"[scheduler] error reporting work item {item.pk}: {e} "
                f"{traceback.format_exc()}"
            )


def _report_outcome(item: Any) -> None:
    """Route a finished dispatch to review or blocked."""
    from server.models.enums.task_enums import TaskCallStatusDetail
    from runtime.workitems.workitem_fsm import WorkItemStateMachine

    detail = item.root_task.status_detail
    outcome = _work_item_outcome_text(item)

    if detail == TaskCallStatusDetail.ENDED_SUCCESS:
        if item.requires_verification:
            WorkItemStateMachine.begin_review(item.pk, outcome)
        else:
            # Success without verification parks for a human.  It must never
            # return to `ready` — see docs/work-items.md §7.4.
            WorkItemStateMachine.report_success(item.pk, outcome)
        return

    WorkItemStateMachine.report_failure(
        item.pk, f"{detail}: {outcome}" if outcome else str(detail)
    )


def _work_item_outcome_text(item: Any) -> str:
    """Summarise the dispatch for ``last_outcome``.

    Prefers the executor's own final_result over the ATC status: §3.1 — a
    crashed tool still ends SUCCESS, so the status alone says nothing about
    whether the work happened.
    """
    from runtime.workitems.work_item_verifier import WorkItemVerifier

    final = WorkItemVerifier._final_result_text(item)  # pylint: disable=protected-access
    detail = item.root_task.status_detail if item.root_task_id and item.root_task else "unknown"
    if final:
        return f"{detail} — final_result: {final}"
    return f"{detail} (no final_result)"


def _verify_work_items() -> None:
    """Dispatch the agent reviewer for items awaiting verification.

    A thin launcher: the review itself runs on a worker so a long LLM turn can
    never stall the tick.

    Only rows with a NULL ``verify_status`` are claimed, and the claim is written
    *before* the worker is dispatched.  That is what makes this idempotent — a
    second tick sees ``pending`` and leaves the in-flight review alone.  It also
    means a reviewer that dies leaves the item pending for a human instead of
    being retried in a loop (``docs/work-items.md`` §8.5).
    """
    from server.models.workitems.enums import WorkItemStatus, WorkItemVerifyStatus
    from server.models.workitems.work_item import WorkItem

    for item in WorkItem.objects.filter(
        status=WorkItemStatus.IN_REVIEW, verify_status__isnull=True
    ).only("pk", "requires_verification"):
        try:
            if not item.requires_verification:
                continue
            claimed = item.atomic_update(
                expect={"verify_status__isnull": True},
                verify_status=WorkItemVerifyStatus.PENDING,
            )
            if not claimed:
                continue
            from server.tasks.task_dispatcher import celery_delay
            from runtime.workitems.work_item_verifier import WorkItemVerifier

            celery_delay(WorkItemVerifier.verify, item.pk)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(
                f"[scheduler] error verifying work item {item.pk}: {e} "
                f"{traceback.format_exc()}"
            )


# Pre-filter floor for the idle-compaction candidate scan: sessions with
# activity newer than this are never eligible. Only a floor — the precise
# per-session ``auto_compact_idle_seconds`` threshold governs firing.
_IDLE_PRECHECK_FLOOR_SECONDS = 120

# Max idle compactions dispatched per tick: drains a backlog of stale
# sessions over several ticks instead of spiking LLM spend at once.
_MAX_IDLE_COMPACTIONS_PER_TICK = 2

# The candidate scan (GROUP BY over active sessions) is throttled to once a
# minute — the idle thresholds it evaluates are >= 120s, so 10s granularity
# is wasted work — and bounded to this many candidates per run.
_IDLE_COMPACT_THROTTLE_KEY = "agentone:idle-compaction"
_IDLE_COMPACT_THROTTLE_SECONDS = 60
_IDLE_COMPACT_CANDIDATE_LIMIT = 50


def _compact_idle_sessions() -> None:
    """Dispatch ``compact_turn`` for quiet, oversized sessions.

    Proactive compaction: a session sitting at 100k tokens for minutes would
    otherwise pay a full cold prefill on its next turn (KV cache expired)
    just before the reactive ``auto_compact_max_tokens`` trigger fires
    anyway. Compacting while the cache is still warm bills the summarization
    prefill at cache-read rates instead.

    A session is eligible only when all hold:

    - active, not archived, and carrying a resolvable session version,
      with idle compaction configured (min tokens > 0 and
      idle seconds > 0 — both unset mean disabled; ``baseagent`` declares
      the stock 50k/240s so the whole tree inherits it),
    - no live work: no non-ended call outside ``HALTED`` (approval/input
      halts count as idle — the boundary guard keeps the open turn live),
      and never ``HALTED_PAUSED`` (paused means hands off),
    - its newest message is older than its idle threshold,
    - its walked context reaches the min-tokens floor with a real boundary.

    The dispatched chain re-verifies idleness at run time (a turn may have
    started in between) and passes through quietly when stale.
    """
    from datetime import timedelta

    from django.db.models import Max

    from runtime.session.session import Session
    from runtime.history_limiter import (
        activity_message_q,
        find_compaction_boundary,
        idle_seconds,
    )
    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.sessions.session import SessionModel
    from server.models.tasks.agent_task_call import AgentTaskCall

    if _throttled(_IDLE_COMPACT_THROTTLE_KEY, _IDLE_COMPACT_THROTTLE_SECONDS):
        return

    floor = timezone.now() - timedelta(seconds=_IDLE_PRECHECK_FLOOR_SECONDS)
    floor_1 = timezone.now() - timedelta(seconds=_IDLE_PRECHECK_FLOOR_SECONDS*20)

    candidate_models = list((
        SessionModel.objects.filter(
            is_active=True,
            is_paused=False,
            # Archived chats are not being resumed right now, so proactively
            # paying to compact them is wasted spend; they compact reactively
            # if the user ever reopens them.
            is_archived=False,
            # Guard against legacy/inconsistent rows whose version pointer is
            # NULL (scripts and hand-made sessions can create a SessionModel,
            # or even a SessionVersionModel, without pointing the session at
            # it).  ``Session`` cannot resolve any setting without a version,
            # so those sessions are simply not candidates.
            latest_session_version__isnull=False,
        )
        # Pre-filter on conversational activity only (same definition as
        # ``idle_seconds``): a framework INFO/marker newer than the last real
        # message must not hold the session in — or push it out of — the
        # candidate window.
        .annotate(last_msg_at=Max(
            "related_messages__created_at",
            filter=activity_message_q("related_messages"),
        ))
        .filter(last_msg_at__lt=floor)
        .filter(last_msg_at__gt=floor_1)
        .order_by("last_msg_at")[:_IDLE_COMPACT_CANDIDATE_LIMIT]
    ))
    if not candidate_models:
        return

    # Batch the live-work probes for all candidates into one query
    # (was 2 exists() per candidate, every tick).
    live_by_session: dict[int, tuple[bool, bool]] = {}
    for row in (
        AgentTaskCall.objects.filter(
            session_id__in=[m.pk for m in candidate_models]
        )
        .exclude(status=TaskCallStatus.ENDED)
        .values("session_id", "status", "status_detail")
    ):
        has_live, has_paused = live_by_session.get(row["session_id"], (False, False))
        live_by_session[row["session_id"]] = (
            has_live or row["status"] != TaskCallStatus.HALTED,
            has_paused or row["status_detail"] == TaskCallStatusDetail.HALTED_PAUSED,
        )

    dispatched = 0
    for session_model in candidate_models:
        if dispatched >= _MAX_IDLE_COMPACTIONS_PER_TICK:
            break
        try:
            has_live, has_paused = live_by_session.get(session_model.pk, (False, False))
            if has_live:
                continue  # live turn, queued work, or retry pending
            if has_paused:
                continue  # paused by user: hands off
            if getattr(session_model, "is_paused", False):
                continue  # soft-paused session: hands off

            session = Session(session_model=session_model)
           
            min_tokens = session.auto_compact_min_tokens or 0
            idle_s = session.auto_compact_idle_seconds or 0
            if min_tokens <= 0 or idle_s <= 0:
                continue
            last_message = session.get_last_message()
            if last_message is None:
                continue
            if (idle_seconds(session) or 0) < idle_s:
                continue
            # Use actual token count from latest SUCCESS response (accurate, not estimated)
            usage = session.context_usage()
            used_tokens = usage.get("used_context_tokens", 0)
            if used_tokens < min_tokens:
                continue
            if find_compaction_boundary(session, last_message) is None:
                continue
            compact_task = session.get_task("compact_turn")
            if compact_task is None:
                continue
            # Fence before dispatch so a turn arriving in the dispatch window
            # cannot insert a message ahead of the boundary.
            from runtime.session.compaction_guard import (
                end_compaction,
                set_compaction_call,
                try_begin_compaction,
            )

            if not try_begin_compaction(session):
                continue  # another compaction already owns this session
            try:
                compact_call = compact_task.delay(
                    message=last_message, idle_trigger=True, trigger="idle"
                )
            except Exception:
                end_compaction(session.model.pk)
                raise
            set_compaction_call(session, compact_call)
            session.set_is_active(False)
            dispatched += 1
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(
                f"[scheduler] error in _compact_idle_sessions "
                f"for session {session_model.pk}: {e}"
            )


_SESSION_FOLDER_SWEEP_KEY = "agentone:session-folder-sweep"
_SESSION_FOLDER_SWEEP_SECONDS = 600


def _sweep_session_folders() -> None:
    """Prune orphaned and empty ended-session folders (at most every 10 min).

    Cheap directory walk plus a per-pk DB lookup; throttled through the cache
    so it does not run on every 10-second tick.
    """
    from django.core.cache import cache

    if not cache.add(
        _SESSION_FOLDER_SWEEP_KEY, 1, _SESSION_FOLDER_SWEEP_SECONDS
    ):
        return
    from runtime.session_folder import cleanup_orphaned_session_folders

    cleanup_orphaned_session_folders()


_TERMINAL_REAP_THROTTLE_KEY = "agentone:terminal-reap"
_TERMINAL_REAP_THROTTLE_SECONDS = 60


def _reap_idle_terminals() -> None:
    """Kill persistent terminals idle past ``TERMINAL_IDLE_TTL_SECONDS``.

    Thin launcher over ``runtime.terminal.reap_idle_terminals`` (which owns
    the tmux calls). Disabled when ``TERMINAL_ENABLED`` is false or the
    TTL is 0. Never raises — errors are logged by the tick isolation.

    Throttled to once a minute: the TTL is an hour, so a 10s cadence only
    re-scans the table (and re-stats tmux sessions) for nothing.
    """
    from django.conf import settings

    if not getattr(settings, "TERMINAL_ENABLED", True):
        return
    ttl = getattr(settings, "TERMINAL_IDLE_TTL_SECONDS", 3600) or 0
    if ttl <= 0:
        return
    if _throttled(_TERMINAL_REAP_THROTTLE_KEY, _TERMINAL_REAP_THROTTLE_SECONDS):
        return
    from runtime.terminal import reap_idle_terminals

    reap_idle_terminals(max_idle_seconds=ttl)
