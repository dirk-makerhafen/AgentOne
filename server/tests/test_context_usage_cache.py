"""Tests for the cached SUCCESS token totals in ``Session.context_usage``.

The lifetime ``Sum()`` over a session's full response history is cached
keyed by ``(session_pk, session_created_at, max SUCCESS response id)``;
``used_context_tokens`` (latest prompt count) is always read fresh.
"""
from __future__ import annotations

from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from runtime.session.session import Session
from server.models.agents.agent import AgentModel
from server.models.agents.agent_version import AgentVersionModel
from server.models.queries.response import Response, ResponseStatus
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.settings import SettingsModel


class ContextUsageCacheTest(TestCase):
    def setUp(self):
        cache.clear()
        self.agent = AgentModel.objects.create(name="usage-agent")
        self.av = AgentVersionModel.objects.create(
            agent=self.agent,
            agent_settings=SettingsModel.objects.create(),
        )
        self.session = SessionModel.objects.create(name="usage-session")
        self.sv = SessionVersionModel.objects.create(
            session=self.session,
            agent=self.agent,
            pinned_agent_version=self.av,
        )
        SessionModel.objects.filter(pk=self.session.pk).update(
            latest_session_version=self.sv
        )
        AgentModel.objects.filter(pk=self.agent.pk).update(
            latest_agent_version=self.av
        )
        self.session.refresh_from_db()
        self.runtime = Session(session_model=self.session)

    def _response(self, status=ResponseStatus.SUCCESS, prompt=0, completion=0,
                  cached=0, reasoning=0):
        return Response.objects.create(
            session=self.session,
            session_version=self.sv,
            status=status,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cached_tokens=cached,
            reasoning_tokens=reasoning,
        )

    def test_totals_sum_over_success_and_used_is_latest_prompt(self):
        self._response(prompt=1000, completion=100, cached=250, reasoning=10)
        self._response(prompt=2000, completion=50, cached=150, reasoning=5)

        usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 3000)
        self.assertEqual(usage["tokens_received"], 150)
        self.assertEqual(usage["tokens_cached"], 400)
        self.assertEqual(usage["tokens_reasoning"], 15)
        self.assertEqual(usage["used_context_tokens"], 2000)
        self.assertAlmostEqual(usage["cache_hit_rate"], 100 / 3000 * 400)

    def test_no_success_response_returns_zero_usage(self):
        self._response(status=ResponseStatus.ACTIVE, prompt=9999)

        usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 0)
        self.assertEqual(usage["used_context_tokens"], 0)

    def test_second_call_hits_cache_without_sum_aggregate(self):
        self._response(prompt=1000, completion=100)
        self._response(prompt=2000, completion=50)
        self.runtime.context_usage()  # warm the cache

        with CaptureQueriesContext(connection) as captured:
            usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 3000)
        sql = " ".join(q["sql"] for q in captured.captured_queries)
        self.assertNotIn("SUM(", sql)

    def test_new_success_response_invalidates_cache(self):
        self._response(prompt=1000, completion=100)
        self.assertEqual(self.runtime.context_usage()["tokens_send"], 1000)

        self._response(prompt=500, completion=25, cached=125, reasoning=7)
        usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 1500)
        self.assertEqual(usage["tokens_received"], 125)
        self.assertEqual(usage["tokens_cached"], 125)
        self.assertEqual(usage["tokens_reasoning"], 7)
        self.assertEqual(usage["used_context_tokens"], 500)

    def test_non_success_response_does_not_change_totals(self):
        self._response(prompt=1000, completion=100)
        self.runtime.context_usage()  # warm the cache

        self._response(status=ResponseStatus.ACTIVE, prompt=7777, completion=777)
        usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 1000)
        self.assertEqual(usage["used_context_tokens"], 1000)

    def test_latest_prompt_is_read_fresh_despite_cached_totals(self):
        latest = self._response(prompt=1000, completion=100)
        self.runtime.context_usage()  # warm the cache

        Response.objects.filter(pk=latest.pk).update(prompt_tokens=4321)
        usage = self.runtime.context_usage()

        self.assertEqual(usage["used_context_tokens"], 4321)

    def test_cache_errors_fail_open_to_direct_aggregation(self):
        self._response(prompt=1000, completion=100, cached=10, reasoning=1)
        real_get, real_set = cache.get, cache.set

        def flaky_get(key, default=None, version=None):
            if str(key).startswith("agentone:context-usage:"):
                raise ConnectionError("redis down")
            return real_get(key, default=default, version=version)

        def flaky_set(key, value, timeout=None, version=None):
            if str(key).startswith("agentone:context-usage:"):
                raise ConnectionError("redis down")
            return real_set(key, value, timeout=timeout, version=version)

        with mock.patch.object(cache, "get", side_effect=flaky_get), \
                mock.patch.object(cache, "set", side_effect=flaky_set):
            usage = self.runtime.context_usage()

        self.assertEqual(usage["tokens_send"], 1000)
        self.assertEqual(usage["tokens_cached"], 10)
        self.assertEqual(usage["used_context_tokens"], 1000)
