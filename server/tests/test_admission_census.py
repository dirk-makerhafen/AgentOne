"""Tests for the stamped parallel census and single-aggregate rate windows.

Covers the admission-census fix from the 2026-12-14 optimisation audit:
* ``AgentTaskRun`` census stamps are filled at creation and
  ``active_call_count`` is an indexed COUNT (plus a self-healing legacy
  fallback for unstamped runs);
* ``usage_windows.window_stats`` / ``grouped_window_stats`` reproduce the
  old per-window COUNT/SUM semantics in one query;
* the provider all-keys branch batches its censuses (one grouped query
  each) without changing per-key reasons;
* Bandit results are cached by content hash (Fix 2).
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from runtime.guardrails import _bandit_memory_cache, check_python_command
from runtime.session.session import Session

from server.models.agents.agent import AgentModel
from server.models.agents.agent_version import AgentVersionModel
from server.models.enums.task_enums import TaskRunStatus
from server.models.providers.api_key import ApiKey
from server.models.providers.api_provider import ApiProvider
from server.models.providers.ai_model_offering import AiModelOffering as AiModel
from server.models.providers.usage_windows import (
    grouped_window_stats,
    window_stats,
)
from server.models.queries.query import Query
from server.models.queries.response import Response
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.settings import SettingsModel
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.tasks.agent_task_run import AgentTaskRun


class CensusTest(TestCase):
    def setUp(self):
        self.provider = ApiProvider.objects.create(name="census-p1")
        self.model = AiModel.objects.create(
            api_provider=self.provider, name="Alpha", provider_model_id="census-alpha"
        )
        self.agent = AgentModel.objects.create(name="census-agent")
        self.av = AgentVersionModel.objects.create(
            agent=self.agent, agent_settings=SettingsModel.objects.create()
        )
        self.session = SessionModel.objects.create(name="census-session")
        self.sv = SessionVersionModel.objects.create(
            session=self.session, agent=self.agent, pinned_agent_version=self.av
        )
        SessionModel.objects.filter(pk=self.session.pk).update(
            latest_session_version=self.sv
        )
        self.session.refresh_from_db()
        AgentModel.objects.filter(pk=self.agent.pk).update(latest_agent_version=self.av)
        runtime = Session(session_model=self.session)
        runtime.set_aimodel(self.model)
        self.pinned_sv = runtime.get_version_model()

    def _active_run(self, session_version) -> AgentTaskRun:
        call = AgentTaskCall.objects.create(
            session=self.session,
            session_version=session_version,
            requires_approval=False,
            max_subtask_errors=0,
            max_subtask_error_rate=0,
            limit_subtask_parallel_runs=0,
            limit_per_instance_parallel_runs=0,
            max_retries=0,
            retry_delay=0,
            retry_requires_approval=False,
        )
        return AgentTaskRun.objects.create(
            agent_task_call=call,
            session=self.session,
            session_version=session_version,
            requires_approval=False,
            max_subtask_errors=0,
            max_subtask_error_rate=0,
            limit_subtask_parallel_runs=0,
            limit_per_instance_parallel_runs=0,
            status=TaskRunStatus.ACTIVE,
        )

    def test_run_creation_stamps_census(self):
        run = self._active_run(self.pinned_sv)
        run.refresh_from_db()
        self.assertEqual(run.census_aimodel_id, self.model.pk)
        self.assertEqual(run.census_api_provider_id, self.provider.pk)

    def test_active_call_count_uses_stamp_without_resolving_runs(self):
        self._active_run(self.pinned_sv)
        self._active_run(self.pinned_sv)
        # Stamped COUNT + empty legacy probe = 2 queries per census, no
        # per-run resolution.
        with self.assertNumQueries(2):
            self.assertEqual(self.model.active_call_count(), 2)
        with self.assertNumQueries(2):
            self.assertEqual(self.provider.active_call_count(), 2)

    def test_unstamped_run_falls_back_and_self_heals(self):
        run = self._active_run(self.pinned_sv)
        AgentTaskRun.objects.filter(pk=run.pk).update(
            census_aimodel=None, census_api_provider=None
        )
        self.assertEqual(self.model.active_call_count(), 1)
        run.refresh_from_db()
        self.assertEqual(run.census_aimodel_id, self.model.pk)
        self.assertEqual(run.census_api_provider_id, self.provider.pk)

    def test_exclude_taskrun_id_skips_self(self):
        run = self._active_run(self.pinned_sv)
        self.assertEqual(self.model.active_call_count(exclude_taskrun_id=run.pk), 0)
        self.assertTrue(
            AiModel.objects.get(pk=self.model.pk).active_call_count() == 1
        )


class WindowStatsTest(TestCase):
    def setUp(self):
        self.provider = ApiProvider.objects.create(name="win-p1")
        self.key_a = ApiKey.objects.create(
            api_provider=self.provider, key="wk-a", enabled=True
        )
        self.key_b = ApiKey.objects.create(
            api_provider=self.provider, key="wk-b", enabled=True
        )
        self.model = AiModel.objects.create(
            api_provider=self.provider, name="Alpha", provider_model_id="win-alpha"
        )
        self.agent = AgentModel.objects.create(name="win-agent")
        self.av = AgentVersionModel.objects.create(
            agent=self.agent, agent_settings=SettingsModel.objects.create()
        )
        self.session = SessionModel.objects.create(name="win-session")
        self.sv = SessionVersionModel.objects.create(
            session=self.session, agent=self.agent, pinned_agent_version=self.av
        )

        def response(key, *, when, status="SUCCESS", prompt=10, completion=5):
            query = Query.objects.create(
                session=self.session, session_version=self.sv, apikey=key, status=status
            )
            resp = Response.objects.create(
                query=query,
                session=self.session,
                session_version=self.sv,
                aimodel=self.model,
                status=status,
                prompt_tokens=prompt,
                completion_tokens=completion,
            )
            Response.objects.filter(pk=resp.pk).update(created_at=when)
            return resp

        now = timezone.now()
        response(self.key_a, when=now)                                        # in all windows
        response(self.key_a, when=now - timedelta(hours=2))                  # today only
        response(self.key_b, when=now - timedelta(days=2))                   # no window
        response(self.key_b, when=now, status="FAILURE")                     # ignored

    def test_window_stats_single_query_semantics(self):
        stats = window_stats(Response.objects.filter(aimodel__api_provider=self.provider))
        self.assertEqual(stats["rpm"], 1)
        self.assertEqual(stats["rph"], 1)
        self.assertEqual(stats["rpd"], 2)
        self.assertEqual(stats["tpm"], 15)
        self.assertEqual(stats["tpd"], 30)

    def test_grouped_window_stats_per_key(self):
        grouped = grouped_window_stats(
            Response.objects.filter(query__apikey__in=[self.key_a, self.key_b]),
            "query__apikey_id",
        )
        self.assertEqual(grouped[self.key_a.pk]["rpm"], 1)
        self.assertEqual(grouped[self.key_a.pk]["rpd"], 2)
        # Key B's only success is 2 days old: outside every window, so the
        # lower-bound filter excludes the group entirely. Callers treat
        # absence as zero windows (EMPTY_WINDOW_STATS).
        self.assertNotIn(self.key_b.pk, grouped)

    def test_provider_all_keys_batching_preserves_reasons(self):
        self.provider.limit_request_per_minute = 1
        self.provider.save()
        # Key A at its rpm cap, key B free -> provider not limited.
        self.assertFalse(self.provider.is_rate_limited()[0])
        # Push B to its cap too -> limited, with per-key rpm reasons.
        query = Query.objects.create(
            session=self.session, session_version=self.sv, apikey=self.key_b, status="SUCCESS"
        )
        Response.objects.create(
            query=query, session=self.session, session_version=self.sv,
            aimodel=self.model, status="SUCCESS",
            prompt_tokens=1, completion_tokens=1,
        )
        limited, reason = self.provider.is_rate_limited()
        self.assertTrue(limited)
        self.assertIn("rpm:1/1", reason)
        self.assertEqual(reason.count("rpm:1/1"), 2)


class BanditCacheTest(TestCase):
    def test_identical_source_runs_bandit_once(self):
        _bandit_memory_cache.clear()
        # Unique source per execution: the shared Redis cache must not leak
        # hits from a previous test run either.
        import uuid

        source = f"import os  # census-test-{uuid.uuid4()}\nplug = eval('1+1')\n"
        with mock.patch(
            "runtime.guardrails._run_bandit_check", wraps=lambda s: [(95, "[B307] eval")]
        ) as runner:
            first = check_python_command(source)
            second = check_python_command(source)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(first.action, "ask")
        self.assertEqual(second.action, "ask")
        self.assertEqual(first.score, second.score)
