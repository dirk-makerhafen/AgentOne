"""Tests for the shared routing/composer catalog snapshot.

Covers ``runtime/routing/catalog_snapshot.py`` (the Redis payload both
``build_chain`` and the aimodel picker now serve from) and the version-bump
hook in ``ObservableMixin.notify_observers``.
"""
from __future__ import annotations

from types import SimpleNamespace

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from runtime.routing import RouteIntent, build_chain
from runtime.routing.catalog_snapshot import VERSION_KEY, catalog_offerings
from runtime.session.aimodel_picker import model_groups, selectable_aimodels
from server.models.enums.provider_enums import HealthStatus
from server.models.providers.ai_model_offering import AiModelOffering
from server.models.providers.api_key import ApiKey
from server.models.providers.api_provider import ApiProvider


class CatalogSnapshotTest(TestCase):
    def setUp(self):
        self.p1 = ApiProvider.objects.create(name="p1", slug="p1")
        self.p2 = ApiProvider.objects.create(name="p2", slug="p2")
        self.key1 = ApiKey.objects.create(
            api_provider=self.p1, key="secret-1", enabled=True, budget=10
        )
        self.key2 = ApiKey.objects.create(
            api_provider=self.p2, key="secret-2", enabled=True, budget=0
        )
        self.alpha1 = AiModelOffering.objects.create(
            api_provider=self.p1,
            name="Alpha",
            provider_model_id="alpha-p1",
            leaderboard_rank=40,
            supports_tool_call=True,
            is_free=True,
        )
        self.alpha2 = AiModelOffering.objects.create(
            api_provider=self.p2,
            name="Alpha",
            provider_model_id="alpha-p2",
            leaderboard_rank=40,
            supports_tool_call=True,
            is_free=True,
        )
        self.beta = AiModelOffering.objects.create(
            api_provider=self.p1,
            name="Beta",
            provider_model_id="beta",
            leaderboard_rank=300,
            supports_tool_call=True,
            is_free=False,
        )

    def _version(self) -> int:
        return int(cache.get(VERSION_KEY) or 0)

    # ------------------------------------------------------------------
    # Reconstruction
    # ------------------------------------------------------------------

    def test_offerings_reconstructed_with_relations(self):
        rows = {row.pk: row for row in catalog_offerings()}
        self.assertEqual(set(rows), {self.alpha1.pk, self.alpha2.pk, self.beta.pk})

        alpha = rows[self.alpha1.pk]
        # Real model instances: equality/hash by pk, relations resolved.
        self.assertEqual(alpha, self.alpha1)
        self.assertEqual(alpha.api_provider.name, "p1")
        self.assertEqual(alpha.api_provider.slug, "p1")
        self.assertEqual(alpha.model.name, "Alpha")
        self.assertEqual(alpha.leaderboard_rank, 40)
        self.assertTrue(alpha.supports_tool_call)

        # Prefetched keys answer enabled/budget without a query, and the
        # payload never carries the stored secret.
        keys = alpha.api_provider.api_keys.all()
        self.assertEqual([k.pk for k in keys], [self.key1.pk])
        self.assertEqual(keys[0].budget, 10)
        self.assertEqual(keys[0].key, "")

    def test_second_read_uses_cache_without_catalog_queries(self):
        catalog_offerings()  # warm the snapshot
        with CaptureQueriesContext(connection) as captured:
            rows = catalog_offerings()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(captured.captured_queries), 0)

    # ------------------------------------------------------------------
    # Shared by routing and the picker
    # ------------------------------------------------------------------

    def test_build_chain_serves_from_snapshot_and_sees_disable(self):
        session = SimpleNamespace()
        chain = build_chain(session, RouteIntent())
        self.assertIn(self.alpha1.pk, {c.offering.pk for c in chain})

        # A normal save bumps the snapshot version, so the next chain
        # rebuild drops the disabled offering immediately.
        self.alpha1.enabled = False
        self.alpha1.save(update_fields=["enabled"])
        chain = build_chain(session, RouteIntent())
        self.assertNotIn(self.alpha1.pk, {c.offering.pk for c in chain})

    def test_health_error_bumps_and_hides_from_selectable(self):
        self.assertIn(self.alpha1.pk, {m.pk for m in selectable_aimodels()})

        self.alpha1.record_health_error(HealthStatus.UNAVAILABLE, "404", sticky=True)
        self.assertNotIn(self.alpha1.pk, {m.pk for m in selectable_aimodels()})

        self.alpha1.clear_health()
        self.assertIn(self.alpha1.pk, {m.pk for m in selectable_aimodels()})

    def test_model_groups_accepts_precomputed_selectable(self):
        only_beta = [m for m in selectable_aimodels() if m.name == "Beta"]
        groups = {g.name: g for g in model_groups(selectable=only_beta)}
        self.assertEqual(set(groups), {"Beta"})

    # ------------------------------------------------------------------
    # Version bumps
    # ------------------------------------------------------------------

    def test_relevant_save_bumps_version(self):
        catalog_offerings()
        before = self._version()
        self.p1.limit_request_per_minute = 5
        self.p1.save(update_fields=["limit_request_per_minute"])
        self.assertGreater(self._version(), before)

    def test_volatile_only_save_does_not_bump_version(self):
        catalog_offerings()
        before = self._version()
        self.p1.last_usage = timezone.now()
        self.p1.save(update_fields=["last_usage"])
        self.assertEqual(self._version(), before)

    def test_key_cooldown_write_does_not_bump_version(self):
        catalog_offerings()
        before = self._version()
        # Cooldowns stay live in the rate limiter; busting the catalog on
        # every 429 would rebuild it under exactly the load we are fixing.
        self.key1.record_provider_cooldown(60)
        self.assertEqual(self._version(), before)

    def test_key_budget_change_bumps_and_affects_routing(self):
        catalog_offerings()
        before = self._version()
        self.key1.budget = 0
        self.key1.save(update_fields=["budget"])
        self.assertGreater(self._version(), before)
        # p1's only key is now free-only, so paid Beta (p1-only) no longer
        # matches; free Alpha on p2 still does.
        chain = build_chain(SimpleNamespace(), RouteIntent())
        pks = {c.offering.pk for c in chain}
        self.assertNotIn(self.beta.pk, pks)
        self.assertIn(self.alpha2.pk, pks)
