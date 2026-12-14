"""Tests for the tick-scheduler scan throttles + data-flow watermark.

Covers the tick scheduler items from the 2026-12-14 optimisation audit
(docs/optimisations.md item 1):
* ``_dispatch_data_flows`` skips the 500-row scan when no flow is active,
  scans only ``pk > watermark`` per flow, advances past examined calls,
  and stops the watermark before a still-pending (throttled) match;
* the 60s ``_throttled`` helper used by idle compaction / terminal reaping;
* ``_compact_idle_sessions`` is throttled (second immediate run is a no-op).
"""
from __future__ import annotations

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from server.models.collections import DataCollection, CollectionItem
from server.models.tasks.agent_task_call import AgentTaskCall
from server.tasks.tick_scheduler import (
    _DATA_FLOW_WATERMARK_PREFIX,
    _IDLE_COMPACT_THROTTLE_KEY,
    _compact_idle_sessions,
    _dispatch_data_flows,
    _throttled,
)
from server.tests.dc_test_helpers import (
    create_agent,
    create_completed_call,
    create_session,
    create_task,
)


class DataFlowWatermarkTest(TestCase):
    def setUp(self):
        self.agent, self.av = create_agent("wm-agent")
        self.task = create_task("wm-func", agent=self.agent)
        self.session, self.sv = create_session(self.agent, self.av)
        self.processor_task = create_task("wm-processor", agent=self.agent)
        self.call1 = create_completed_call(
            self.agent, self.task, self.session, self.sv, carguments={"n": 1}
        )
        self.call2 = create_completed_call(
            self.agent, self.task, self.session, self.sv, carguments={"n": 2}
        )
        self.flow = DataCollection.objects.create(
            name="wm.stream",
            sources=[{"type": "query", "agent": ["wm-agent"], "function": ["wm-func"]}],
            processor={"agent": "wm-agent", "function": "wm-processor"},
        )
        self.wm_key = f"{_DATA_FLOW_WATERMARK_PREFIX}{self.flow.pk}"

    def test_no_active_flow_skips_call_scan(self):
        DataCollection.objects.filter(pk=self.flow.pk).update(is_active=False)
        with CaptureQueriesContext(connection) as ctx:
            _dispatch_data_flows()
        queries = [q["sql"] for q in ctx.captured_queries]
        self.assertTrue(queries)  # the flows probe ran
        self.assertFalse(any("server_agenttaskcall" in q for q in queries))

    def test_watermark_advances_and_pending_not_skipped(self):
        _dispatch_data_flows()
        self.assertEqual(
            CollectionItem.objects.filter(collection=self.flow).count(), 1
        )
        # One dispatch per tick: watermark stops before the pending call2.
        self.assertEqual(cache.get(self.wm_key), self.call2.pk - 1)

        # Next tick dispatches the pending call and advances past it.
        _dispatch_data_flows()
        self.assertEqual(
            CollectionItem.objects.filter(collection=self.flow).count(), 2
        )
        self.assertEqual(cache.get(self.wm_key), self.call2.pk)

        # Steady state: a further tick examines nothing new, dispatches none.
        _dispatch_data_flows()
        self.assertEqual(
            CollectionItem.objects.filter(collection=self.flow).count(), 2
        )

    def test_new_call_after_watermark_is_picked_up(self):
        _dispatch_data_flows()
        _dispatch_data_flows()
        call3 = create_completed_call(
            self.agent, self.task, self.session, self.sv, carguments={"n": 3}
        )
        _dispatch_data_flows()
        self.assertEqual(cache.get(self.wm_key), call3.pk)
        self.assertEqual(
            CollectionItem.objects.filter(collection=self.flow).count(), 3
        )


class TickLockTest(TestCase):
    def test_tick_skipped_while_lock_held_and_released_after_run(self):
        from unittest import mock

        from server.tasks.tick_scheduler import (
            _TICK_LOCK_KEY,
            tick_scheduler,
        )

        cache.delete(_TICK_LOCK_KEY)
        with mock.patch(
            "server.tasks.tick_scheduler._tick_scheduler_body"
        ) as body:
            tick_scheduler.run()
            body.assert_called_once()
            # Lock released after a completed tick.
            self.assertIsNone(cache.get(_TICK_LOCK_KEY))

            cache.set(_TICK_LOCK_KEY, "other-worker", timeout=9)
            tick_scheduler.run()
            body.assert_called_once()  # unchanged: skipped while held
            cache.delete(_TICK_LOCK_KEY)


class ThrottleTest(TestCase):
    def test_throttled_helper(self):
        cache.delete("test-throttle-key")
        self.assertFalse(_throttled("test-throttle-key", 60))  # first: runs
        self.assertTrue(_throttled("test-throttle-key", 60))   # second: skip
        cache.delete("test-throttle-key")
        self.assertFalse(_throttled("test-throttle-key", 60))

    def test_compact_idle_sessions_throttled(self):
        cache.delete(_IDLE_COMPACT_THROTTLE_KEY)
        _compact_idle_sessions()  # claims the throttle slot
        self.assertIsNotNone(cache.get(_IDLE_COMPACT_THROTTLE_KEY))
        with CaptureQueriesContext(connection) as ctx:
            _compact_idle_sessions()  # throttled: no DB work at all
        self.assertEqual(len(ctx.captured_queries), 0)
        cache.delete(_IDLE_COMPACT_THROTTLE_KEY)


class ReleaseBatchingTest(TestCase):
    """Batched paused/dangling/FIFO probes for the queued release pass."""

    def setUp(self):
        self.agent, self.av = create_agent("batch-agent")
        self.ingest_task = create_task("process_turn", agent=self.agent)
        self.session, self.sv = create_session(self.agent, self.av)

    def _call(self, *, detail, status="WAITING", session=None, sv=None, args=None):
        call = create_completed_call(
            self.agent, self.ingest_task, session or self.session, sv or self.sv,
            carguments=args or {},
        )
        AgentTaskCall.objects.filter(pk=call.pk).update(
            status_detail=detail, status=status
        )
        call.refresh_from_db()
        return call

    def test_paused_session_ids_one_query(self):
        from server.models.sessions.session import SessionModel
        from server.tasks.tick_scheduler import _paused_session_ids

        SessionModel.objects.filter(pk=self.session.pk).update(is_paused=True)
        with CaptureQueriesContext(connection) as ctx:
            paused = _paused_session_ids([self.session.pk, self.session.pk, 999999])
        self.assertEqual(paused, {self.session.pk})
        self.assertEqual(len(ctx.captured_queries), 1)

    def test_dangling_refs_resolved_in_one_query(self):
        from server.models.enums.task_enums import TaskCallStatusDetail
        from server.tasks.tick_scheduler import _dangling_call_pks

        target = self._call(detail=TaskCallStatusDetail.ENDED_SUCCESS, status="ENDED")
        bad = self._call(detail=TaskCallStatusDetail.WAITING_QUEUE)
        ok = self._call(detail=TaskCallStatusDetail.WAITING_QUEUE)
        AgentTaskCall.objects.filter(pk=bad.pk).update(
            carguments_json={"ref": {"_type": "AgentTaskCall", "pk": target.pk}}
        )
        AgentTaskCall.objects.filter(pk=ok.pk).update(
            carguments_json=[{"_type": "AgentTaskCall", "pk": ok.pk}]
        )
        bad.refresh_from_db()
        ok.refresh_from_db()
        AgentTaskCall.objects.filter(pk=target.pk).delete()

        with CaptureQueriesContext(connection) as ctx:
            dangling = _dangling_call_pks([bad, ok])
        self.assertEqual(dangling, {bad.pk})
        ref_queries = [
            q for q in ctx.captured_queries if "server_agenttaskcall" in q["sql"]
        ]
        self.assertEqual(len(ref_queries), 1)

    def test_queue_blocked_matches_per_call_semantics(self):
        from server.models.enums.task_enums import TaskCallStatusDetail
        from server.tasks.tick_scheduler import _queue_blocked_call_ids

        first = self._call(detail=TaskCallStatusDetail.WAITING_QUEUE)
        second = self._call(detail=TaskCallStatusDetail.WAITING_QUEUE)
        names = {first.task_definition_id: "process_turn"}
        blocked = _queue_blocked_call_ids([first, second], names)
        self.assertEqual(blocked, {second.pk})  # FIFO: older parked call wins

        # A live turn in the session blocks even the head of the queue.
        self._call(
            detail=TaskCallStatusDetail.ACTIVE_RUNNING, status="ACTIVE"
        )
        blocked = _queue_blocked_call_ids([first, second], names)
        self.assertEqual(blocked, {first.pk, second.pk})

        # Non-ingest calls are never FIFO-blocked.
        names[first.task_definition_id] = "some_tool"
        self.assertEqual(_queue_blocked_call_ids([first], names), set())


class WorkItemOutcomeLimitTest(TestCase):
    def test_scan_is_sql_filtered_and_limited(self):
        from unittest import mock

        from server.models.workitems.enums import WorkItemStatus
        from server.models.workitems.work_item import WorkItem
        from server.tasks.tick_scheduler import _report_work_item_outcomes

        agent, av = create_agent("outcome-agent")
        task = create_task("outcome-func", agent=agent)
        session, sv = create_session(agent, av)
        ended = create_completed_call(agent, task, session, sv)
        AgentTaskCall.objects.filter(pk=ended.pk).update(status="ENDED")
        live = create_completed_call(agent, task, session, sv)

        for i in range(3):
            WorkItem.objects.create(
                title=f"t{i}", body="b",
                status=WorkItemStatus.IN_PROGRESS, root_task=ended,
            )
        WorkItem.objects.create(
            title="live", body="b",
            status=WorkItemStatus.IN_PROGRESS, root_task=live,
        )

        with mock.patch("server.tasks.tick_scheduler._report_outcome") as report:
            with CaptureQueriesContext(connection) as ctx:
                _report_work_item_outcomes()
        self.assertEqual(report.call_count, 3)  # live root task never reaches it
        self.assertTrue(
            any("LIMIT 100" in q["sql"] for q in ctx.captured_queries),
            [q["sql"][:120] for q in ctx.captured_queries],
        )


class PropagateResolveOnceTest(TestCase):
    def test_resolve_in_scope_once_per_name_and_scope(self):
        from unittest import mock

        from server.tasks.tick_scheduler import _propagate_from_collections

        agent, av = create_agent("prop-batch-agent")
        task = create_task("prop-batch-source", agent=agent)
        create_task("prop-batch-processor", agent=agent)
        session, sv = create_session(agent, av)
        source = DataCollection.objects.create(name="prop-batch.stream")
        DataCollection.objects.create(
            name="prop-batch-derived",
            sources=[{"type": "stream", "stream": "prop-batch.stream"}],
            processor={"agent": "prop-batch-agent", "function": "prop-batch-processor"},
        )
        call = create_completed_call(agent, task, session, sv)
        for i in range(3):
            CollectionItem.objects.create(
                collection=source, member=f"m{i}", score=float(i),
                value={"i": i}, source_call=call,
            )

        with mock.patch.object(
            DataCollection, "resolve_in_scope", wraps=DataCollection.resolve_in_scope
        ) as resolve:
            _propagate_from_collections()
        self.assertEqual(resolve.call_count, 1)


class ReconcileBatchTest(TestCase):
    def test_reconcile_uses_one_batched_success_run_query(self):
        from server.models.tasks.agent_task_run import AgentTaskRun
        from server.tasks.tick_scheduler import _reconcile_collection_items

        agent, av = create_agent("reconcile-agent")
        task = create_task("reconcile-func", agent=agent)
        session, sv = create_session(agent, av)
        flow = DataCollection.objects.create(name="reconcile.stream")

        def processor_call(result, *, pinned):
            call = create_completed_call(agent, task, session, sv)
            run = AgentTaskRun.objects.create(
                agent_task_call=call, session=session, session_version=sv,
                requires_approval=False, max_subtask_errors=0,
                max_subtask_error_rate=0, limit_subtask_parallel_runs=0,
                limit_per_instance_parallel_runs=0, status="SUCCESS",
                result_json=result,
            )
            if pinned:
                AgentTaskCall.objects.filter(pk=call.pk).update(
                    taskcall_result_run_id=run.pk
                )
            return call

        dispatch_source = create_completed_call(agent, task, session, sv)
        items = []
        for i, (result, pinned) in enumerate([({"v": 1}, True), ({"v": 2}, False)]):
            items.append(CollectionItem.objects.create(
                collection=flow, member=f"m{i}", source_call=processor_call(result, pinned=pinned),
                dispatch_source_call=dispatch_source,
            ))

        with CaptureQueriesContext(connection) as ctx:
            _reconcile_collection_items()

        for item, expected in zip(items, [{"v": 1}, {"v": 2}]):
            item.refresh_from_db()
            self.assertEqual(item.value, expected)
            self.assertIsNotNone(item.reconciled_at)
        batch_queries = [
            q["sql"] for q in ctx.captured_queries
            if "server_agenttaskrun" in q["sql"] and " IN " in q["sql"]
        ]
        self.assertEqual(len(batch_queries), 1)
