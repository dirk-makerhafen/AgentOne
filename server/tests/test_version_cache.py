"""Immutable version/snapshot cache (server.models.immutable_cache).

Covers the per-process snapshot cache shared by ``SettingsModel`` and the
version models: populate-on-save, fresh-instance-per-hit (mutation and
copy-on-write isolation), and eviction on queryset update/delete.
"""
from django.test import TestCase

from server.models.agents.agent import AgentModel
from server.models.agents.agent_version import AgentVersionModel
from server.models.immutable_cache import (
    clear_immutable_cache,
    fetch_immutable,
)
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.settings import SettingsModel
from server.models.skills.skill_version import SkillModelVersion


class SettingsCacheTest(TestCase):
    def setUp(self):
        clear_immutable_cache(SettingsModel)

    def test_save_populates_cache(self):
        row = SettingsModel.objects.create(max_retries=3, toolNames=["a"])
        with self.assertNumQueries(0):
            fetched = fetch_immutable(SettingsModel, row.pk)
        self.assertEqual(fetched.pk, row.pk)
        self.assertEqual(fetched.max_retries, 3)
        # A fresh instance per hit, never the shared/cached object.
        self.assertIsNot(fetched, row)
        self.assertIsNot(fetched, fetch_immutable(SettingsModel, row.pk))

    def test_cold_fetch_populates(self):
        row = SettingsModel.objects.create(max_retries=4)
        clear_immutable_cache(SettingsModel)
        with self.assertNumQueries(1):
            fetch_immutable(SettingsModel, row.pk)
        with self.assertNumQueries(0):
            fetch_immutable(SettingsModel, row.pk)

    def test_mutation_does_not_poison_cache(self):
        row = SettingsModel.objects.create(max_retries=3, toolNames=["a"])
        fetched = fetch_immutable(SettingsModel, row.pk)
        fetched.max_retries = 99
        fetched.toolNames.append("evil")
        again = fetch_immutable(SettingsModel, row.pk)
        self.assertEqual(again.max_retries, 3)
        self.assertEqual(again.toolNames, ["a"])

    def test_copy_on_write_pk_none_is_safe(self):
        row = SettingsModel.objects.create(max_retries=3)
        fetched = fetch_immutable(SettingsModel, row.pk)
        fetched.pk = None
        fetched.max_retries = 8
        fetched.save()
        self.assertNotEqual(fetched.pk, row.pk)
        # The original row's snapshot is untouched.
        self.assertEqual(fetch_immutable(SettingsModel, row.pk).max_retries, 3)
        self.assertEqual(fetch_immutable(SettingsModel, fetched.pk).max_retries, 8)

    def test_queryset_update_evicts(self):
        row = SettingsModel.objects.create(max_retries=3)
        self.assertEqual(fetch_immutable(SettingsModel, row.pk).max_retries, 3)
        SettingsModel.objects.filter(pk=row.pk).update(max_retries=7)
        self.assertEqual(fetch_immutable(SettingsModel, row.pk).max_retries, 7)

    def test_delete_evicts(self):
        row = SettingsModel.objects.create(max_retries=3)
        pk = row.pk
        self.assertEqual(fetch_immutable(SettingsModel, pk).pk, pk)
        row.delete()
        with self.assertRaises(SettingsModel.DoesNotExist):
            fetch_immutable(SettingsModel, pk)

    def test_none_and_missing_pk(self):
        self.assertIsNone(fetch_immutable(SettingsModel, None))
        with self.assertRaises(SettingsModel.DoesNotExist):
            fetch_immutable(SettingsModel, 999999999)


class AgentVersionCacheTest(TestCase):
    def setUp(self):
        clear_immutable_cache(AgentVersionModel)
        clear_immutable_cache(SettingsModel)
        self.agent = AgentModel.objects.create(name="cache-agent")
        self.settings = SettingsModel.objects.create(max_retries=5)
        self.version = AgentVersionModel.objects.create(
            agent=self.agent, version_number=1, agent_settings=self.settings,
        )

    def test_fetch_caches_and_resolve_setting_is_query_free(self):
        clear_immutable_cache(AgentVersionModel)
        clear_immutable_cache(SettingsModel)
        version = fetch_immutable(AgentVersionModel, self.version.pk)
        # Settings populated on their own save; warm both explicitly after
        # the cold fetch above cached the version.
        fetch_immutable(SettingsModel, self.settings.pk)
        with self.assertNumQueries(0):
            self.assertEqual(version.resolve_setting("max_retries"), 5)

    def test_cached_get_via_manager(self):
        fetched = AgentVersionModel.objects.cached_get(self.version.pk)
        self.assertEqual(fetched.pk, self.version.pk)
        self.assertEqual(fetched.agent_settings_id, self.settings.pk)


class SessionVersionCacheTest(TestCase):
    def setUp(self):
        clear_immutable_cache(SessionVersionModel)
        clear_immutable_cache(SettingsModel)
        clear_immutable_cache(AgentVersionModel)
        self.agent = AgentModel.objects.create(name="cache-session-agent")
        self.settings = SettingsModel.objects.create(max_retries=6)
        self.session = SessionModel.objects.create(name="cache-session")
        self.version = SessionVersionModel.objects.create(
            session=self.session,
            agent=self.agent,
            version_number=1,
            session_settings=self.settings,
        )
        SessionModel.objects.filter(pk=self.session.pk).update(
            latest_session_version=self.version
        )
        self.session.refresh_from_db()

    def test_runtime_get_version_model_uses_cache(self):
        from runtime.session.session import Session

        runtime = Session(self.session)
        clear_immutable_cache(SessionVersionModel)
        with self.assertNumQueries(1):
            version = runtime.get_version_model()
        self.assertEqual(version.pk, self.version.pk)
        with self.assertNumQueries(0):
            again = runtime.get_version_model()
            settings = runtime._session_settings()
        self.assertEqual(again.pk, self.version.pk)
        self.assertEqual(settings.max_retries, 6)
        self.assertIsNot(version, again)

    def test_runtime_copy_on_write_does_not_poison_cache(self):
        from runtime.session.session import Session

        runtime = Session(self.session)
        version = runtime.get_version_model()
        version.pk = None
        version.version_number += 1
        version.save()
        self.assertNotEqual(version.pk, self.version.pk)
        self.assertEqual(
            fetch_immutable(SessionVersionModel, self.version.pk).version_number, 1
        )


class TaskAndSkillVersionCacheTest(TestCase):
    def setUp(self):
        clear_immutable_cache(SkillModelVersion)

    def test_task_definition_version_cached_get(self):
        from server.models.tasks.task_definition import TaskDefinition
        from server.models.tasks.task_definition_version import (
            TaskDefinitionVersion,
        )

        clear_immutable_cache(TaskDefinitionVersion)
        td = TaskDefinition.objects.create(name="cachetdv")
        tdv = TaskDefinitionVersion.objects.create(
            task_definition=td,
            description="test",
            function_schema={"type": "object", "properties": {}},
            task_type="TOOL",
        )
        clear_immutable_cache(TaskDefinitionVersion)
        with self.assertNumQueries(1):
            first = TaskDefinitionVersion.objects.cached_get(tdv.pk)
        with self.assertNumQueries(0):
            second = TaskDefinitionVersion.objects.cached_get(tdv.pk)
        self.assertEqual(first.pk, second.pk)
        self.assertIsNot(first, second)
        self.assertEqual(second.function_schema, {"type": "object", "properties": {}})

    def test_skill_version_cached_get(self):
        row = SkillModelVersion.objects.create(description="d", version_number=1)
        clear_immutable_cache(SkillModelVersion)
        with self.assertNumQueries(1):
            fetch_immutable(SkillModelVersion, row.pk)
        with self.assertNumQueries(0):
            fetched = fetch_immutable(SkillModelVersion, row.pk)
        self.assertEqual(fetched.description, "d")
