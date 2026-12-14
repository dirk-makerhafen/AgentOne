"""Cron message storage and content-addressing tests.

Cron job manifest files have been removed; cron jobs are DB-canonical.
"""
from __future__ import annotations

import json
import uuid
from hashlib import sha256

from django.core.cache import cache as django_cache
from django.test import TestCase

from runtime.cron.content import build_cron_message
from server.models import content as content_module
from server.models.content import (
    GenericContent,
    resolve_generic_content_refs,
)
from server.models.cron import Cronjob


class BuildCronMessageTest(TestCase):
    def test_plain_text_without_function(self):
        message = build_cron_message("hello", "")
        self.assertEqual(message.content_type, "TEXT")
        self.assertEqual(message.get(), "hello")

    def test_json_string_with_function(self):
        message = build_cron_message('{"limit": 10}', "command")
        self.assertEqual(message.content_type, "JSON")
        self.assertEqual(message.get(), {"limit": 10})

    def test_mapping_with_function(self):
        message = build_cron_message({"limit": 10}, "task")
        self.assertEqual(message.content_type, "JSON")
        self.assertEqual(message.get(), {"limit": 10})

    def test_empty_message_with_function_is_empty_kwargs(self):
        message = build_cron_message("", "tool")
        self.assertEqual(message.content_type, "JSON")
        self.assertEqual(message.get(), {})

    def test_invalid_json_with_function_raises(self):
        with self.assertRaises(ValueError):
            build_cron_message("not json", "task")

    def test_mapping_without_function_becomes_text(self):
        message = build_cron_message({"limit": 10}, "")
        self.assertEqual(message.content_type, "TEXT")
        self.assertEqual(json.loads(message.get()), {"limit": 10})


class GenericContentAddressingTest(TestCase):
    """The primary key must always equal the SHA-256 of the stored content."""

    def test_from_text_key_matches_content(self):
        row = GenericContent.from_text("original")
        self.assertEqual(row.pk, sha256(b"original").hexdigest())
        self.assertEqual(sha256(row.content.encode()).hexdigest(), row.pk)

    def test_from_data_key_matches_content(self):
        data = {"limit": 10}
        row = GenericContent.from_data(data)
        self.assertEqual(row.content, json.dumps(data, sort_keys=True))
        self.assertEqual(sha256(row.content.encode()).hexdigest(), row.pk)


def _ref(pk):
    return {"_type": "GenericContent", "pk": pk}


class GenericContentCacheTest(TestCase):
    """Two-layer (memory + shared) cache for GenericContent resolution."""

    def setUp(self):
        self._pks = []
        content_module._generic_content_memory_cache.clear()

    def tearDown(self):
        for pk in self._pks:
            content_module._generic_content_memory_cache.pop(pk, None)
            django_cache.delete(content_module._generic_content_cache_key(pk))

    def _unique_text(self, label):
        return f"{label}-{uuid.uuid4().hex}"

    def _track(self, row):
        self._pks.append(row.pk)
        return row

    def _clear_caches(self, pk):
        content_module._generic_content_memory_cache.pop(pk, None)
        django_cache.delete(content_module._generic_content_cache_key(pk))

    def test_create_prefills_both_layers(self):
        text = self._unique_text("prefill")
        row = self._track(GenericContent.from_text(text))
        # In-process layer populated at creation ...
        self.assertEqual(
            content_module._generic_content_memory_cache.get(row.pk), ("TEXT", text)
        )
        # ... and the shared layer, which is what other workers read.
        self.assertEqual(
            django_cache.get(content_module._generic_content_cache_key(row.pk)),
            ("TEXT", text),
        )
        # Resolution right after creation needs no DB query.
        with self.assertNumQueries(0):
            self.assertEqual(resolve_generic_content_refs(_ref(row.pk)), text)

    def test_shared_layer_serves_after_memory_loss(self):
        text = self._unique_text("shared")
        row = self._track(GenericContent.from_text(text))
        # Simulate another worker/process: cold memory, warm shared cache.
        content_module._generic_content_memory_cache.pop(row.pk, None)
        with self.assertNumQueries(0):
            self.assertEqual(resolve_generic_content_refs(_ref(row.pk)), text)
        # The shared hit repopulates the in-process layer.
        self.assertEqual(
            content_module._generic_content_memory_cache.get(row.pk), ("TEXT", text)
        )

    def test_cold_cache_bulk_fetch_is_one_query(self):
        rows = []
        for label in ("cold-a", "cold-b", "cold-c"):
            text = self._unique_text(label)
            # Direct create bypasses prefill, as for rows predating the cache.
            row = self._track(
                GenericContent.objects.create(
                    sha256=sha256(text.encode()).hexdigest(),
                    content=text,
                    content_type="TEXT",
                )
            )
            self._clear_caches(row.pk)
            rows.append((row, text))
        payload = {
            "first": _ref(rows[0][0].pk),
            "nested": [_ref(rows[1][0].pk), {"again": _ref(rows[0][0].pk)}],
            "last": _ref(rows[2][0].pk),
        }
        with self.assertNumQueries(1):
            resolved = resolve_generic_content_refs(payload)
        self.assertEqual(
            resolved,
            {
                "first": rows[0][1],
                "nested": [rows[1][1], {"again": rows[0][1]}],
                "last": rows[2][1],
            },
        )
        # Second resolution is served entirely from cache.
        with self.assertNumQueries(0):
            resolve_generic_content_refs(payload)

    def test_json_values_are_fresh_objects_per_resolve(self):
        data = {"items": [1, 2, 3]}
        row = self._track(GenericContent.from_data(data))
        first = resolve_generic_content_refs(_ref(row.pk))
        first["items"].append(99)
        second = resolve_generic_content_refs(_ref(row.pk))
        self.assertEqual(second, data)

    def test_missing_pk_keeps_ref_dict(self):
        ref = _ref(sha256(self._unique_text("missing").encode()).hexdigest())
        self.assertEqual(resolve_generic_content_refs({"x": ref}), {"x": ref})

    def test_corrupt_json_keeps_ref_dict(self):
        raw = self._unique_text("corrupt-json")
        row = self._track(
            GenericContent.objects.create(
                sha256=sha256(raw.encode()).hexdigest(),
                content=raw,
                content_type="JSON",
            )
        )
        self.assertEqual(resolve_generic_content_refs(_ref(row.pk)), _ref(row.pk))


class CronDbBehaviorTest(TestCase):
    """DB-canonical cron behavior (manifest files removed)."""

    def test_refresh_from_disk_is_noop(self):
        job = Cronjob.objects.create(
            name="db-job",
            schedule="0 9 * * *",
            function_type="command",
            function_name="update_timeline",
            message=build_cron_message({"limit": 10}, "command"),
        )
        job.refresh_from_disk()
        job.refresh_from_db()
        self.assertEqual(job.function_type, "command")
        self.assertEqual(job.function_name, "update_timeline")
        self.assertEqual(job.message.get(), {"limit": 10})
