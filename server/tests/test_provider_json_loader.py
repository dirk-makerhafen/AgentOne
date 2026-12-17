"""Tests for the generated-JSON provider/model catalog loader.

Covers ``load_providers_json``: provider upsert, exact and ``~N`` ranks,
capability/context mapping, free-tier verdicts, multiple API model ids and
disable-missing semantics.
"""
import json
import shutil
import tempfile
from pathlib import Path

from django.test import TestCase

from registry.loader.load_providers_json import load_providers_json
from server.models.providers.ai_model import AiModel as RawModel
from server.models.providers.ai_model_offering import AiModelOffering
from server.models.providers.api_provider import ApiProvider


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _provider(slug: str, **extra) -> dict:
    return {
        "_generated_by": "registry.catalog",
        "api_base": "https://api.example.com/v1",
        "name": "Example Provider",
        "slug": slug,
        **extra,
    }


def _model(provider: str, slug: str, **extra) -> dict:
    return {
        "_generated_by": "registry.catalog",
        "context_window": 131072,
        "max_output_tokens": 8192,
        "model": slug,
        "name": slug,
        "provider": provider,
        "provider_model_ids": [slug],
        **extra,
    }


class ProviderJsonLoaderTest(TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self.providers = self._tmp / "providers"
        self.free = self._tmp / "free"
        self.providers.mkdir()
        self.free.mkdir()

    def _load(self, **kwargs):
        details = []
        count = load_providers_json(self.providers, self.free, details, **kwargs)
        return count, details

    def test_common_model_card_supplies_raw_facts(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            {
                "_generated_by": "registry.catalog",
                "provider": "example",
                "model": "test-model",
                "provider_model_ids": ["test-model-2026"],
                "context_window": 65536,
            },
        )
        _write_json(
            self._tmp / "models" / "test-model.json",
            {
                "_generated_by": "registry.catalog",
                "slug": "test-model",
                "name": "Test Model",
                "developer": "TestDev",
                "context_window": 131072,
                "max_output_tokens": 8192,
                "tool_call": True,
                "aliases": ["test-model", "test-model-2026"],
            },
        )

        count, _ = self._load()
        self.assertEqual(count, 1)
        raw = RawModel.objects.get(slug="test-model")
        self.assertEqual(raw.name, "Test Model")
        self.assertEqual(raw.developer, "TestDev")
        self.assertEqual(raw.context_length, 131072)
        self.assertTrue(raw.supports_tool_call)
        offering = AiModelOffering.objects.get(api_provider__slug="example")
        self.assertEqual(offering.model_id, raw.pk)
        self.assertEqual(offering.provider_model_id, "test-model-2026")
        self.assertEqual(offering.context_window_override, 65536)
        self.assertEqual(offering.name, "Test Model")

    def test_provider_and_model_upsert_with_exact_rank(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model(
                "example", "test-model",
                developer="TestDev", canonical_id="testdev/test-model", family="test",
                leaderboard_id="test-model", leaderboard_rank=42,
                reasoning=True, tool_call=True,
                modalities={"input": ["text", "image"], "output": ["text"]},
            ),
        )
        count, _ = self._load()
        self.assertEqual(count, 1)
        provider = ApiProvider.objects.get(slug="example")
        self.assertEqual(provider.url, "https://api.example.com/v1")
        raw = RawModel.objects.get(slug="test-model")
        self.assertEqual(raw.name, "test-model")
        self.assertEqual(raw.developer, "TestDev")
        self.assertEqual(raw.canonical_id, "testdev/test-model")
        self.assertEqual(raw.leaderboard_id, "test-model")
        self.assertEqual(raw.leaderboard_rank, 42)
        self.assertFalse(raw.leaderboard_rank_is_estimate)
        self.assertTrue(raw.supports_reasoning)
        self.assertTrue(raw.supports_tool_call)
        self.assertTrue(raw.vision)
        self.assertEqual(raw.context_length, 131072)
        offering = AiModelOffering.objects.get(api_provider=provider, provider_model_id="test-model")
        self.assertEqual(offering.model, raw)
        self.assertEqual(offering.leaderboard_rank, 42)
        self.assertTrue(offering.enabled)

    def test_estimated_rank_becomes_int_plus_flag(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model", leaderboard_rank_estimated="~120"),
        )
        self._load()
        raw = RawModel.objects.get(slug="test-model")
        self.assertEqual(raw.leaderboard_rank, 120)
        self.assertTrue(raw.leaderboard_rank_is_estimate)
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.leaderboard_rank_is_estimate)

    def test_free_verdict_sets_conditions_and_limits(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model"),
        )
        _write_json(
            self.free / "example.json",
            {
                "generated_from": "free-reviews",
                "provider": "example",
                "candidates": [{
                    "model": "test-model",
                    "provider_model_id": "test-model",
                    "verdict": "free",
                    "verified": "2026-11-24",
                    "conditions": "Free with signup",
                    "limits": {"rpm": 20, "tpd": 1000},
                }],
            },
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.is_free)
        self.assertEqual(offering.conditions, "Free with signup")
        self.assertEqual(offering.free_verified, "2026-11-24")
        self.assertEqual(offering.limit_request_per_minute, 20)
        self.assertEqual(offering.limit_tokens_per_day, 1000)

    def test_rejected_verdict_is_not_free(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "test-model.json", _model("example", "test-model"))
        _write_json(
            self.free / "example.json",
            {
                "generated_from": "free-reviews",
                "provider": "example",
                "candidates": [{
                    "model": "test-model",
                    "provider_model_id": "test-model",
                    "verdict": "rejected",
                    "conditions": "Paid only",
                }],
            },
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertFalse(offering.is_free)

    def test_is_free_flag_from_model_record(self):
        """Unreviewed candidates with an explicit isFree flag are still free."""
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model", isFree=True),
        )
        _write_json(
            self.free / "example.json",
            {"generated_from": "free-reviews", "provider": "example", "candidates": [
                {"model": "test-model", "provider_model_id": "test-model"},
            ]},
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.is_free)
        self.assertEqual(offering.free_verified, "")

    def test_zero_pricing_from_model_record(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model",
                   pricing={"prompt": "0", "completion": "0"}),
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.is_free)

    def test_free_marker_in_model_id(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model", provider_model_ids=["vendor/model:free"]),
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="vendor/model:free")
        self.assertTrue(offering.is_free)

    def test_rejected_verdict_overrides_model_free_signal(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model", isFree=True),
        )
        _write_json(
            self.free / "example.json",
            {"generated_from": "free-reviews", "provider": "example", "candidates": [{
                "model": "test-model", "provider_model_id": "test-model",
                "verdict": "rejected",
            }]},
        )
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertFalse(offering.is_free)

    def test_no_evidence_preserves_existing_free_state(self):
        provider = ApiProvider.objects.create(slug="example", name="Example", url="https://example.com/v1")
        raw = RawModel.objects.create(slug="test-model", name="test-model")
        AiModelOffering.objects.create(
            api_provider=provider, model=raw, provider_model_id="test-model",
            is_free=True, conditions="Curated free tier", free_verified="2026-01-01",
        )
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "test-model.json", _model("example", "test-model"))
        self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.is_free)
        self.assertEqual(offering.conditions, "Curated free tier")
        self.assertEqual(offering.free_verified, "2026-01-01")

    def test_second_load_with_disable_missing_is_a_noop(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "test-model.json", _model("example", "test-model"))
        self._load(disable_missing=True)
        _, details = self._load(disable_missing=True)
        actions = [d.get("action", "") for d in details]
        self.assertNotIn("updated", actions)
        self.assertFalse([a for a in actions if a.startswith("disabled")])

    def test_multiple_provider_model_ids_create_multiple_offerings(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(
            self.providers / "example" / "test-model.json",
            _model("example", "test-model", provider_model_ids=["alias-1", "alias-2"]),
        )
        self._load()
        self.assertEqual(AiModelOffering.objects.count(), 2)
        self.assertEqual(RawModel.objects.count(), 1)

    def test_provider_without_api_base_keeps_existing_url(self):
        provider = ApiProvider.objects.create(
            slug="example", name="Example", url="https://curated.example.com/v1"
        )
        record = _provider("example")
        record.pop("api_base")
        _write_json(self.providers / "example" / "example.json", record)
        self._load()
        provider.refresh_from_db()
        self.assertEqual(provider.url, "https://curated.example.com/v1")

    def test_disable_missing_disables_absent_rows(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "test-model.json", _model("example", "test-model"))
        self._load()
        stale_provider = ApiProvider.objects.create(slug="stale", name="Stale", url="https://stale.example/v1")
        stale_offering = AiModelOffering.objects.create(
            api_provider=stale_provider,
            model=RawModel.objects.get(slug="test-model"),
            provider_model_id="stale-model",
        )
        self._load(disable_missing=True)
        stale_provider.refresh_from_db()
        stale_offering.refresh_from_db()
        self.assertFalse(stale_provider.enabled)
        self.assertFalse(stale_offering.enabled)
        self.assertTrue(AiModelOffering.objects.get(provider_model_id="test-model").enabled)

    def test_custom_provider_and_offerings_survive_disable_missing(self):
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        self._load()
        custom = ApiProvider.objects.create(
            slug="my-omlx", name="My OMLX", url="http://127.0.0.1:8000/v1",
            is_local=True, is_custom=True,
        )
        offering = AiModelOffering.objects.create(
            api_provider=custom,
            model=RawModel.objects.create(name="custom-model"),
            provider_model_id="custom-model",
            is_cloud=True,
        )
        self._load(disable_missing=True)
        custom.refresh_from_db()
        offering.refresh_from_db()
        self.assertTrue(custom.enabled)
        self.assertTrue(offering.enabled)

    def test_oversized_conditions_truncated_with_warning(self):
        max_length = AiModelOffering._meta.get_field("conditions").max_length
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "test-model.json", _model("example", "test-model"))
        _write_json(
            self.free / "example.json",
            {
                "generated_from": "free-reviews",
                "provider": "example",
                "candidates": [{
                    "model": "test-model",
                    "provider_model_id": "test-model",
                    "verdict": "free",
                    "verified": "2026-11-24",
                    "conditions": "x" * (max_length + 88),
                }],
            },
        )
        _, details = self._load()
        offering = AiModelOffering.objects.get(provider_model_id="test-model")
        self.assertTrue(offering.is_free)
        self.assertEqual(len(offering.conditions), max_length)
        warnings = [d for d in details if d.get("action") == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("test-model.json", warnings[0]["path"])
        self.assertIn(str(self.free / "example.json"), warnings[0]["warning"])

    def test_bad_offering_does_not_abort_load_and_names_file(self):
        from unittest import mock

        _write_json(self.providers / "example" / "example.json", _provider("example"))
        _write_json(self.providers / "example" / "bad-model.json", _model("example", "bad-model"))
        _write_json(
            self.providers / "example" / "good-model.json",
            _model("example", "good-model"),
        )
        original = AiModelOffering.save

        def flaky(offering, *args, **kwargs):
            if offering.provider_model_id == "bad-model":
                raise ValueError("simulated DB failure")
            return original(offering, *args, **kwargs)

        # Force the bulk write to fail so the row-by-row fallback (which is the
        # path that isolates a single bad record) runs with one bad offering.
        with mock.patch.object(
            AiModelOffering.objects, "bulk_create", side_effect=RuntimeError("bulk failed")
        ), mock.patch.object(AiModelOffering, "save", autospec=True, side_effect=flaky):
            _, details = self._load()
        # The good offering still loaded; the bad one is reported with its file.
        self.assertTrue(AiModelOffering.objects.filter(provider_model_id="good-model").exists())
        errors = [d for d in details if d.get("action") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("bad-model.json", errors[0]["path"])
        self.assertIn("bad-model.json", errors[0]["error"])
        self.assertIn("simulated DB failure", errors[0]["error"])

    def test_user_managed_provider_fields_preserved(self):
        provider = ApiProvider.objects.create(slug="example", name="Mine", url="https://mine.example/v1")
        # An ApiKey row marks the provider as user-managed.
        from server.models.providers.api_key import ApiKey
        ApiKey.objects.create(api_provider=provider, comment="my key", key="secret")
        _write_json(self.providers / "example" / "example.json", _provider("example"))
        self._load()
        provider.refresh_from_db()
        self.assertEqual(provider.name, "Mine")
        self.assertEqual(provider.url, "https://mine.example/v1")
