"""Regression tests for the transitive dependency gate.

Production failure (2026-12-14, session 91090): a ``workflow_collect``
call (``__on_ref_failure__="wait"``) was dispatched the moment its *direct*
step calls ended, but resolving its arguments recursed into the nested
workflow run's result — a list of still-running step calls — and
``get_result(timeout=0)`` raised ``TimeoutError``, failing the collect run
permanently.  The gate must consider transitive references, and the tick
must recheck WAITING_DEPENDENCY calls so the collect eventually dispatches
when the transitive closure ends (nothing event-notifies it).
"""
from __future__ import annotations

from unittest import mock

from django.test import TestCase

from runtime.tasks.call_scheduler import CallScheduler
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.tasks.agent_task_run import AgentTaskRun
from server.tasks.tick_scheduler import _release_dependency_wait_calls
from server.tests.dc_test_helpers import (
    create_agent,
    create_completed_call,
    create_session,
    create_task,
)


class TransitiveDependencyGateTest(TestCase):
    def setUp(self):
        self.agent, self.av = create_agent("gate-agent")
        self.task = create_task("gate-func", agent=self.agent)
        self.session, self.sv = create_session(self.agent, self.av)

    def _call(self, *, status, detail, args=None):
        call = create_completed_call(
            self.agent, self.task, self.session, self.sv, carguments=args or {}
        )
        AgentTaskCall.objects.filter(pk=call.pk).update(
            status=status, status_detail=detail
        )
        call.refresh_from_db()
        return call

    def _scenario(self):
        """grandchild (running) ← child result ← parent (collect, waiting)."""
        grandchild = self._call(
            status=TaskCallStatus.ACTIVE,
            detail=TaskCallStatusDetail.ACTIVE_RUNNING,
        )
        child = self._call(
            status=TaskCallStatus.ENDED,
            detail=TaskCallStatusDetail.ENDED_SUCCESS,
        )
        child_run = AgentTaskRun.objects.create(
            agent_task_call=child,
            session=self.session,
            session_version=self.sv,
            requires_approval=False,
            max_subtask_errors=0,
            max_subtask_error_rate=0,
            limit_subtask_parallel_runs=0,
            limit_per_instance_parallel_runs=0,
            status="SUCCESS",
            result_json=[{"_type": "AgentTaskCall", "pk": grandchild.pk}],
        )
        AgentTaskCall.objects.filter(pk=child.pk).update(
            taskcall_result_run_id=child_run.pk
        )
        parent = self._call(
            status=TaskCallStatus.WAITING,
            detail=TaskCallStatusDetail.WAITING_DEPENDENCY,
            args={"__on_ref_failure__": "wait"},
        )
        parent.taskcall_arg_references.add(child)
        return grandchild, child, parent

    def test_transitive_pending_detected(self):
        grandchild, _child, parent = self._scenario()
        parent.refresh_from_db()
        self.assertTrue(CallScheduler._transitive_refs_pending(parent))

        AgentTaskCall.objects.filter(pk=grandchild.pk).update(
            status=TaskCallStatus.ENDED,
            status_detail=TaskCallStatusDetail.ENDED_SUCCESS,
        )
        parent.refresh_from_db()
        self.assertFalse(CallScheduler._transitive_refs_pending(parent))

    def test_no_arg_refs_is_never_pending(self):
        lone = self._call(
            status=TaskCallStatus.WAITING,
            detail=TaskCallStatusDetail.WAITING_DEPENDENCY,
        )
        lone.refresh_from_db()
        self.assertFalse(CallScheduler._transitive_refs_pending(lone))

    def test_dispatch_held_until_transitive_refs_end_then_tick_releases(self):
        grandchild, _child, parent = self._scenario()

        # Direct references have ended, but the transitive grandchild is
        # still running: the wait-policy event path must not dispatch.
        with mock.patch.object(CallScheduler, "start_new_taskrun") as start:
            CallScheduler._wait_if_refs_pending(parent.pk)
            start.assert_not_called()
        parent.refresh_from_db()
        self.assertEqual(
            parent.status_detail, TaskCallStatusDetail.WAITING_DEPENDENCY
        )

        # Grandchild ends; nothing event-notifies the collect call (it is
        # not a direct dependent), so the tick recheck must dispatch it.
        AgentTaskCall.objects.filter(pk=grandchild.pk).update(
            status=TaskCallStatus.ENDED,
            status_detail=TaskCallStatusDetail.ENDED_SUCCESS,
        )
        with mock.patch.object(CallScheduler, "start_new_taskrun") as start:
            _release_dependency_wait_calls()
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0], parent.pk)
        parent.refresh_from_db()
        self.assertEqual(parent.status_detail, TaskCallStatusDetail.WAITING_QUEUE)
