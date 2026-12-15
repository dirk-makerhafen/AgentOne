"""Terminal AgentTaskCall/AgentTaskRun per-PK cache (immutable_cache).

Covers optimisation item 2: terminal rows (call ENDED; run SUCCESS/FAILURE)
are immutable, so ``objects.cached_get()`` serves them from a per-process
snapshot after one DB fetch, while live rows are never cached and always
hit the DB.  Eviction on queryset update (pk-targeted and bulk), bulk
writes, and delete; fresh-instance-per-hit isolation; and the
``get_result`` / arg-resolution hot paths.
"""
from django.test import TestCase

from server.models.agents.agent import AgentModel
from server.models.enums.task_enums import TaskCallStatus, TaskRunStatus
from server.models.immutable_cache import clear_immutable_cache, fetch_terminal
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.settings import SettingsModel
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.tasks.agent_task_run import AgentTaskRun

_CALL_DEFAULTS = {
    "requires_approval": False,
    "max_subtask_errors": 0,
    "max_subtask_error_rate": 0,
    "limit_subtask_parallel_runs": 0,
    "limit_per_instance_parallel_runs": 0,
    "max_retries": 0,
    "retry_delay": 0,
    "retry_requires_approval": False,
}

# AgentTaskRun has no retry policy fields (those live on the call).
_RUN_DEFAULTS = {
    "requires_approval": False,
    "max_subtask_errors": 0,
    "max_subtask_error_rate": 0,
    "limit_subtask_parallel_runs": 0,
    "limit_per_instance_parallel_runs": 0,
}


class TerminalCacheTestBase(TestCase):
    def setUp(self):
        clear_immutable_cache(AgentTaskCall)
        clear_immutable_cache(AgentTaskRun)
        self.agent = AgentModel.objects.create(name="terminal-cache-agent")
        self.settings = SettingsModel.objects.create(max_retries=5)
        self.session = SessionModel.objects.create(name="terminal-cache-session")
        self.sv = SessionVersionModel.objects.create(
            session=self.session,
            agent=self.agent,
            version_number=1,
            session_settings=self.settings,
        )

    def make_call(self, status=TaskCallStatus.NEW, **kwargs):
        return AgentTaskCall.objects.create(
            session=self.session,
            session_version=self.sv,
            status=status,
            **{**_CALL_DEFAULTS, **kwargs},
        )

    def make_run(self, call, status=TaskRunStatus.NEW, **kwargs):
        return AgentTaskRun.objects.create(
            agent_task_call=call,
            session=self.session,
            session_version=self.sv,
            status=status,
            **{**_RUN_DEFAULTS, **kwargs},
        )

    def make_terminal_pair(self, result=42):
        """An ENDED call with a SUCCESS result run carrying *result*."""
        call = self.make_call(status=TaskCallStatus.ENDED)
        run = self.make_run(
            call, status=TaskRunStatus.SUCCESS, result_json=result
        )
        AgentTaskCall.objects.filter(pk=call.pk).update(taskcall_result_run=run)
        call.refresh_from_db()
        return call, run


class TerminalCallCacheTest(TerminalCacheTestBase):
    def test_terminal_call_cached_after_one_fetch(self):
        call, _run = self.make_terminal_pair()
        clear_immutable_cache(AgentTaskCall)
        with self.assertNumQueries(1):
            fetched = AgentTaskCall.objects.cached_get(call.pk)
        self.assertEqual(fetched.status, TaskCallStatus.ENDED)
        with self.assertNumQueries(0):
            again = AgentTaskCall.objects.cached_get(call.pk)
        self.assertIsNot(fetched, again)

    def test_terminal_call_created_with_status_populates_on_save(self):
        call = self.make_call(status=TaskCallStatus.ENDED)
        with self.assertNumQueries(0):
            fetched = AgentTaskCall.objects.cached_get(call.pk)
        self.assertEqual(fetched.pk, call.pk)

    def test_live_call_is_never_cached(self):
        call = self.make_call(status=TaskCallStatus.ACTIVE)
        with self.assertNumQueries(1):
            AgentTaskCall.objects.cached_get(call.pk)
        with self.assertNumQueries(1):
            AgentTaskCall.objects.cached_get(call.pk)

    def test_transition_to_terminal_then_cached(self):
        call = self.make_call(status=TaskCallStatus.NEW)
        AgentTaskCall.objects.cached_get(call.pk)  # live: not cached
        AgentTaskCall.objects.filter(pk=call.pk).update(
            status=TaskCallStatus.ENDED
        )
        # First terminal fetch hits the DB once and populates...
        with self.assertNumQueries(1):
            fetched = AgentTaskCall.objects.cached_get(call.pk)
        self.assertEqual(fetched.status, TaskCallStatus.ENDED)
        # ...and the next one is query-free.
        with self.assertNumQueries(0):
            AgentTaskCall.objects.cached_get(call.pk)

    def test_queryset_update_evicts_terminal_entry(self):
        call = self.make_call(status=TaskCallStatus.ENDED, priority=1)
        self.assertEqual(AgentTaskCall.objects.cached_get(call.pk).priority, 1)
        AgentTaskCall.objects.filter(pk=call.pk).update(priority=7)
        with self.assertNumQueries(1):
            fetched = AgentTaskCall.objects.cached_get(call.pk)
        self.assertEqual(fetched.priority, 7)

    def test_bulk_filter_update_evicts_terminal_entry(self):
        call = self.make_call(status=TaskCallStatus.ENDED, priority=1)
        AgentTaskCall.objects.cached_get(call.pk)
        AgentTaskCall.objects.filter(session_id=self.session.pk).update(priority=9)
        self.assertEqual(AgentTaskCall.objects.cached_get(call.pk).priority, 9)

    def test_delete_evicts(self):
        call = self.make_call(status=TaskCallStatus.ENDED)
        pk = call.pk
        AgentTaskCall.objects.cached_get(pk)
        call.delete()
        with self.assertRaises(AgentTaskCall.DoesNotExist):
            AgentTaskCall.objects.cached_get(pk)

    def test_mutation_does_not_poison_cache(self):
        call = self.make_call(
            status=TaskCallStatus.ENDED, carguments_json={"a": [1]}, priority=1
        )
        fetched = AgentTaskCall.objects.cached_get(call.pk)
        fetched.priority = 99
        fetched.carguments_json["a"].append(2)
        again = AgentTaskCall.objects.cached_get(call.pk)
        self.assertEqual(again.priority, 1)
        self.assertEqual(again.carguments_json, {"a": [1]})

    def test_none_and_missing_pk(self):
        self.assertIsNone(AgentTaskCall.objects.cached_get(None))
        self.assertIsNone(fetch_terminal(AgentTaskCall, None))
        with self.assertRaises(AgentTaskCall.DoesNotExist):
            AgentTaskCall.objects.cached_get(999999999)


class TerminalRunCacheTest(TerminalCacheTestBase):
    def test_terminal_run_cached_after_one_fetch(self):
        for status in (TaskRunStatus.SUCCESS, TaskRunStatus.FAILURE):
            with self.subTest(status=status):
                run = self.make_run(
                    self.make_call(), status=status, result_json={"r": 1}
                )
                clear_immutable_cache(AgentTaskRun)
                with self.assertNumQueries(1):
                    fetched = AgentTaskRun.objects.cached_get(run.pk)
                self.assertEqual(fetched.result_json, {"r": 1})
                with self.assertNumQueries(0):
                    AgentTaskRun.objects.cached_get(run.pk)

    def test_waiting_run_is_never_cached(self):
        run = self.make_run(
            self.make_call(), status=TaskRunStatus.WAITING_RESULTTASKS
        )
        with self.assertNumQueries(1):
            AgentTaskRun.objects.cached_get(run.pk)
        with self.assertNumQueries(1):
            AgentTaskRun.objects.cached_get(run.pk)

    def test_pk_update_evicts_without_extra_select(self):
        """filter(pk=...).update() must evict (proven from the query tree)
        without the extra pk-collection SELECT the base class performs."""
        run = self.make_run(
            self.make_call(), status=TaskRunStatus.SUCCESS, result_json="old"
        )
        AgentTaskRun.objects.cached_get(run.pk)
        with self.assertNumQueries(1):  # the UPDATE itself, nothing else
            AgentTaskRun.objects.filter(pk=run.pk).update(result_json="new")
        with self.assertNumQueries(1):
            fetched = AgentTaskRun.objects.cached_get(run.pk)
        self.assertEqual(fetched.result_json, "new")

    def test_atomic_update_evicts(self):
        run = self.make_run(
            self.make_call(), status=TaskRunStatus.SUCCESS, result_json="old"
        )
        AgentTaskRun.objects.cached_get(run.pk)
        run.atomic_update(result_json="new")
        self.assertEqual(AgentTaskRun.objects.cached_get(run.pk).result_json, "new")

    def test_bulk_create_caches_only_terminal(self):
        call = self.make_call()
        done, live = AgentTaskRun.objects.bulk_create(
            [
                AgentTaskRun(
                    agent_task_call=call, session=self.session,
                    session_version=self.sv, status=TaskRunStatus.SUCCESS,
                    result_json="done", **_RUN_DEFAULTS,
                ),
                AgentTaskRun(
                    agent_task_call=call, session=self.session,
                    session_version=self.sv, status=TaskRunStatus.ACTIVE,
                    **_RUN_DEFAULTS,
                ),
            ]
        )
        with self.assertNumQueries(0):
            self.assertEqual(
                AgentTaskRun.objects.cached_get(done.pk).result_json, "done"
            )
        with self.assertNumQueries(1):
            AgentTaskRun.objects.cached_get(live.pk)

    def test_delete_evicts(self):
        run = self.make_run(self.make_call(), status=TaskRunStatus.FAILURE)
        pk = run.pk
        AgentTaskRun.objects.cached_get(pk)
        run.delete()
        with self.assertRaises(AgentTaskRun.DoesNotExist):
            AgentTaskRun.objects.cached_get(pk)


class TerminalResultResolutionTest(TerminalCacheTestBase):
    def test_call_get_result_uses_cached_terminal_run(self):
        call, run = self.make_terminal_pair(result={"answer": 42})
        # Warm the run cache, then get_result on a fresh call instance
        # must not query (no FK fetch, no run fetch).
        AgentTaskRun.objects.cached_get(run.pk)
        fresh = AgentTaskCall.objects.get(pk=call.pk)
        with self.assertNumQueries(0):
            result = fresh.get_result(timeout=0, recursive=True)
        self.assertEqual(result, {"answer": 42})

    def test_ended_call_without_result_run_still_returns_none(self):
        call = self.make_call(status=TaskCallStatus.ENDED)
        self.assertIsNone(call.get_result(timeout=0))

    def test_arg_resolution_uses_cached_terminal_call(self):
        call, _run = self.make_terminal_pair(result=42)
        referrer = self.make_call(
            carguments_json={"x": {"_type": "AgentTaskCall", "pk": call.pk}}
        )
        # Warm both caches (terminal call + its terminal result run).
        AgentTaskCall.objects.cached_get(call.pk)
        fresh = AgentTaskCall.objects.get(pk=referrer.pk)
        with self.assertNumQueries(0):
            resolved = fresh._resolve_call_arguments(timeout=0, recursive=True)
        self.assertEqual(resolved, {"x": 42})
