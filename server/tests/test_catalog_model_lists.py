"""Tests for authenticated provider model-list discovery."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

from registry.catalog.build import build_dataset
from registry.catalog.credentials import Credential, resolve_credentials
from registry.catalog.dates import is_constant_model_list_field, model_list_dates
from registry.catalog.model_cards import build_common_cards, offering_record
from registry.catalog.sources import (
    SourceBundle,
    auth_headers,
    fetch_provider_model_lists,
    model_list_url,
)


def test_credential_precedence_db_then_env_then_default():
    providers = {
        "groq": {"slug": "groq", "env": ["GROQ_API_KEY"]},
        "openrouter": {"slug": "openrouter", "env": ["OPENROUTER_API_KEY"]},
        "opencode-zen": {
            "slug": "opencode-zen",
            "env": ["OPENCODE_API_KEY"],
            "default_api_key": "public",
        },
        "google-gemini": {
            "slug": "google-gemini",
            "aliases": ["google"],
            "env": ["GEMINI_API_KEY"],
        },
    }
    resolved = resolve_credentials(
        providers,
        db_keys={"groq": Credential("db-groq-key", "db")},
        environ={
            "GROQ_API_KEY": "env-groq-key",
            "OPENROUTER_API_KEY": "env-openrouter-key",
            "GEMINI_API_KEY": "env-gemini-key",
        },
    )
    assert resolved["groq"] == Credential("db-groq-key", "db")
    assert resolved["openrouter"] == Credential("env-openrouter-key", "env:OPENROUTER_API_KEY")
    assert resolved["google-gemini"] == Credential("env-gemini-key", "env:GEMINI_API_KEY")
    assert resolved["opencode-zen"] == Credential("public", "provider-default")


def test_credential_aliases_match_db_slugs():
    resolved = resolve_credentials(
        {"opencode": {"env": []}},
        db_keys={"opencode-zen": Credential("db-zen-key", "db")},
        environ={},
    )
    assert resolved["opencode"].key == "db-zen-key"


def test_non_secret_env_names_are_ignored():
    record = {
        "vertex": {
            "slug": "vertex",
            "env": [
                "GOOGLE_VERTEX_PROJECT",
                "GOOGLE_VERTEX_LOCATION",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "CLOUDFLARE_ACCOUNT_ID",
            ],
            "default_api_key": "",
        }
    }
    assert not resolve_credentials(record, db_keys={}, environ={
        "GOOGLE_VERTEX_PROJECT": "my-project",
        "GOOGLE_VERTEX_LOCATION": "europe-west1",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/key.json",
        "CLOUDFLARE_ACCOUNT_ID": "abc123",
    })


def test_auth_headers_follow_provider_family():
    assert auth_headers(
        "groq", {"api_base": "https://api.groq.com/openai/v1"}, "secret"
    ) == {"Authorization": "Bearer secret"}
    assert auth_headers(
        "google-gemini",
        {"api_base": "https://generativelanguage.googleapis.com/v1beta"},
        "secret",
    ) == {"x-goog-api-key": "secret"}
    assert auth_headers(
        "anthropic", {"api_base": "https://api.anthropic.com/v1"}, "secret"
    ) == {"x-api-key": "secret", "anthropic-version": "2023-06-01"}
    assert auth_headers(
        "minimax", {"api_base": "https://api.minimax.io/anthropic/v1"}, "secret"
    ) == {"x-api-key": "secret", "anthropic-version": "2023-06-01"}
    # Keyless placeholder tokens never become auth headers.
    assert not auth_headers("opencode-zen", {"api_base": "https://opencode.ai/zen/v1"}, "public")
    assert not auth_headers("local", {"api_base": "http://localhost:1234/v1"}, "local")


def test_model_list_url_handles_versioned_bases():
    assert model_list_url("google-gemini", "https://generativelanguage.googleapis.com/v1beta") == (
        "https://generativelanguage.googleapis.com/v1beta/models"
    )
    assert model_list_url("google-gemini", "https://generativelanguage.googleapis.com") == (
        "https://generativelanguage.googleapis.com/v1beta/models"
    )
    assert model_list_url("cohere", "https://api.cohere.com/v2") == "https://api.cohere.com/v2/models"
    assert model_list_url("z-ai", "https://api.z.ai/api/paas/v4") == (
        "https://api.z.ai/api/paas/v4/models"
    )
    assert model_list_url("anthropic", "https://api.anthropic.com/v1") == (
        "https://api.anthropic.com/v1/models"
    )
    assert model_list_url("deepseek-platform", "https://api.deepseek.com") == (
        "https://api.deepseek.com/v1/models"
    )


def test_build_dataset_adds_provider_listed_models_without_overwriting():
    bundle = SourceBundle(
        opencode={
            "probe": {
                "id": "probe",
                "name": "Probe",
                "api": "https://api.probe.example/v1",
                "models": {"alpha": {"name": "Alpha", "limit": {"context": 8000}}},
            }
        },
        provider_models={
            "probe": {
                "_meta": {"provider": "probe", "status": "ok"},
                "data": {
                    "object": "list",
                    "data": [
                        {"id": "alpha", "context_length": 16000},
                        {"id": "beta", "context_length": 32000, "name": "Beta"},
                    ],
                },
            },
            "ghost": {"data": [{"id": "unknown-model"}]},
        },
    )
    providers, models = build_dataset(bundle, age_cutoff=0, knowledge_cutoff=0)

    assert set(providers) == {"probe"}
    assert ("probe", "probe-alpha") in models
    assert models[("probe", "probe-alpha")]["name"] == "Alpha"  # curated value wins
    assert models[("probe", "probe-alpha")]["context_window"] == 8000  # opencode value wins
    assert models[("probe", "probe-alpha")]["provider_model_ids"] == ["alpha"]
    # The live model list confirms the same ID; provenance keeps the
    # higher-priority source instead of duplicating the pair.
    assert models[("probe", "probe-alpha")]["sources"] == [
        {"source": "opencode-models-api", "provider": "probe", "raw_id": "alpha"}
    ]

    beta = models[("probe", "probe-beta")]
    assert beta["name"] == "Beta"
    assert beta["context_window"] == 32000
    assert beta["sources"] == [
        {"source": "provider-models-api", "provider": "probe", "raw_id": "beta"}
    ]

    assert ("ghost", "unknown-model") not in models


def test_model_list_dates_parse_explicit_and_epoch_fields():
    assert model_list_dates({"release_date": "2026-10-17", "knowledge": "2025-05"}) == {
        "release_date": "2026-10-17",
        "knowledge_cutoff": "2025-05",
    }
    # OpenAI-style epoch seconds and milliseconds.
    assert model_list_dates({"created": 1704067200})["release_date"] == "2024-01-01"
    assert model_list_dates({"created": 1704067200000})["release_date"] == "2024-01-01"
    # A generic "row refreshed" timestamp must not defeat the age cutoff.
    assert model_list_dates({"updated": 1704067200}) == {}
    # A placeholder timestamp on every row is not treated as a date.
    assert is_constant_model_list_field(
        [{"created": 1626777600}, {"created": 1626777600}], "created"
    )
    assert not is_constant_model_list_field(
        [{"created": 1704067200}, {"created": 1704067201}], "created"
    )
    assert not is_constant_model_list_field([{"created": 1704067200}], "created")
    assert model_list_dates({"created": 123}) == {}


def test_build_dataset_applies_cutoffs_to_discovered_models():
    bundle = SourceBundle(
        opencode={
            "probe": {
                "id": "probe",
                "name": "Probe",
                "api": "https://api.probe.example/v1",
                "models": {"alpha": {"name": "Alpha"}},
            }
        },
        provider_models={
            "probe": {
                "data": {
                    "data": [
                        {"id": "old-release", "release_date": "2020-01-01"},
                        {"id": "new-release", "release_date": "2026-11-01"},
                        {
                            "id": "old-epoch",
                            "created": int(
                                datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
                            ),
                        },
                        {
                            "id": "new-epoch",
                            "created": int(
                                datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
                            ),
                        },
                        {"id": "undated"},
                        {
                            "id": "old-knowledge",
                            "release_date": "2026-11-01",
                            "knowledge": "2020-01-01",
                        },
                    ]
                }
            }
        },
    )
    _, models = build_dataset(
        bundle,
        age_cutoff=18,
        knowledge_cutoff=24,
        today=date(2026, 12, 12),
    )

    assert ("probe", "old-release") not in models
    assert ("probe", "old-epoch") not in models
    assert ("probe", "old-knowledge") not in models
    assert ("probe", "new-release") in models
    assert ("probe", "new-epoch") in models
    # Existing policy: a missing date is not evidence of age.
    assert ("probe", "undated") in models


def test_common_cards_split_shared_facts_and_keep_offering_overrides():
    models = {
        ("groq", "alpha"): {
            "_generated_by": "registry.catalog",
            "provider": "groq",
            "model": "alpha",
            "name": "Alpha",
            "context_window": 131072,
            "max_output_tokens": 8192,
            "cost": {"input": 1, "output": 2},
            "provider_model_ids": ["alpha-2026"],
            "aliases": ["alpha", "alpha-2026"],
            "sources": [
                {"source": "opencode-models-api", "provider": "groq", "raw_id": "alpha-2026"}
            ],
        },
        ("router", "alpha"): {
            "_generated_by": "registry.catalog",
            "provider": "router",
            "model": "alpha",
            "name": "Alpha",
            "context_window": 65536,
            "cost": {"input": 0, "output": 0},
            "provider_model_ids": ["vendor/alpha"],
            "aliases": ["alpha", "vendor/alpha"],
            "sources": [
                {"source": "provider-models-api", "provider": "router", "raw_id": "vendor/alpha"}
            ],
        },
    }
    cards = build_common_cards(models)
    card = cards["alpha"]

    assert card["slug"] == "alpha"
    assert card["name"] == "Alpha"
    assert card["context_window"] == 131072  # opencode priority wins
    assert "cost" not in card  # pricing is offering-specific
    assert "provider_model_ids" not in card
    assert card["aliases"] == ["alpha", "alpha-2026", "vendor/alpha"]
    assert card["source_names"] == ["opencode-models-api", "provider-models-api"]

    offering = offering_record("router", "alpha", models[("router", "alpha")], card)
    assert offering["provider"] == "router"
    assert offering["model"] == "alpha"
    assert offering["provider_model_ids"] == ["vendor/alpha"]
    assert offering["cost"] == {"input": 0, "output": 0}
    assert offering["context_window"] == 65536  # genuine per-provider override
    assert "name" not in offering  # same as the common card
    assert "aliases" not in offering


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.ok = 200 <= status_code < 300

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_fetch_provider_model_lists_uses_auth_and_never_caches_the_key(
    tmp_path: Path, monkeypatch
):
    calls: list[dict[str, str]] = []

    def fake_get(url, *, timeout, headers):  # pylint: disable=unused-argument
        calls.append(headers)
        return _FakeResponse(200, {"data": [{"id": "model-a"}]})

    monkeypatch.setattr("registry.catalog.sources.requests.get", fake_get)
    cache = tmp_path / "cache"
    result = fetch_provider_model_lists(
        {"probe": {"api_base": "https://api.probe.example/v1"}},
        cache,
        credentials={"probe": Credential("super-secret-key", "env:PROBE_API_KEY")},
    )

    assert calls[0]["Authorization"] == "Bearer super-secret-key"
    assert result["probe"]["_meta"]["auth"] == "env:PROBE_API_KEY"
    cached_text = (cache / "model-lists" / "probe.json").read_text()
    assert "super-secret-key" not in cached_text
    assert "env:PROBE_API_KEY" in cached_text


def test_fetch_provider_model_lists_falls_back_to_anonymous_on_auth_failure(
    tmp_path: Path, monkeypatch
):
    calls: list[dict[str, str]] = []

    def fake_get(url, *, timeout, headers):  # pylint: disable=unused-argument
        calls.append(headers)
        if len(calls) == 1:
            return _FakeResponse(401)
        return _FakeResponse(200, {"data": [{"id": "public-model"}]})

    monkeypatch.setattr("registry.catalog.sources.requests.get", fake_get)
    cache = tmp_path / "cache"
    result = fetch_provider_model_lists(
        {"probe": {"api_base": "https://api.probe.example/v1"}},
        cache,
        credentials={"probe": Credential("stale-key", "db")},
    )

    assert calls[0]["Authorization"] == "Bearer stale-key"
    assert "Authorization" not in calls[1]
    assert result["probe"]["_meta"]["auth"] == "anonymous-fallback"
    manifest = json.loads((cache / "model-lists" / "manifest.json").read_text())
    assert "stale-key" not in json.dumps(manifest)
