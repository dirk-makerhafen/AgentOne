import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase

from registry.loader.load_providers import load_providers_manifest
from server.models.providers.api_provider import ApiProvider
from server.models.queries.response import ResponseStatus

# pylint: disable=protected-access  # testing the internal routing helper

CALL_LLM_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / ".agentone" / "scripts" / "core" / "call_llm.py"
)


def _load_call_llm():
    spec = importlib.util.spec_from_file_location("agentone_call_llm_under_test", CALL_LLM_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LiteLLMRoutingTest(SimpleTestCase):
    """Routing from an ``ApiProvider`` to a LiteLLM model string."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.call_llm = _load_call_llm()

    def test_native_prefix_provider(self):
        provider = ApiProvider(name="Groq", litellm_prefix="groq")
        self.assertEqual(
            self.call_llm._get_litellm_model_name(provider, "moonshotai/kimi-k2-instruct"),
            "groq/moonshotai/kimi-k2-instruct",
        )

    def test_gemini_prefix(self):
        provider = ApiProvider(name="Google", litellm_prefix="gemini")
        self.assertEqual(
            self.call_llm._get_litellm_model_name(provider, "gemini-3.6-flash"),
            "gemini/gemini-3.6-flash",
        )

    def test_openai_compatible_fallback(self):
        provider = ApiProvider(name="Nvidia", url="https://integrate.api.nvidia.com/v1")
        self.assertEqual(
            self.call_llm._get_litellm_model_name(provider, "z-ai/glm-5.2"),
            "openai/z-ai/glm-5.2",
        )

    def test_blank_prefix_is_openai_compatible(self):
        provider = ApiProvider(name="Ollama Cloud", litellm_prefix="   ")
        self.assertEqual(
            self.call_llm._get_litellm_model_name(provider, "minimax-m3"),
            "openai/minimax-m3",
        )

    def test_no_provider_falls_back_to_openai(self):
        self.assertEqual(
            self.call_llm._get_litellm_model_name(None, "some-model"),
            "openai/some-model",
        )

    def test_invalid_prefixes_fall_back_to_openai(self):
        """Stale curated slugs or trailing slashes must not break calls."""
        for prefix in ("invented-gateway", "groq/", "openai-compatible", "   "):
            with self.subTest(prefix=prefix):
                provider = ApiProvider(
                    name="Legacy", url="https://example.test/v1", litellm_prefix=prefix
                )
                self.assertEqual(
                    self.call_llm._get_litellm_model_name(provider, "model-v1"),
                    "openai/model-v1",
                )
                self.assertEqual(self.call_llm._native_litellm_prefix(provider), "")

    def test_exact_native_prefix_is_kept(self):
        provider = ApiProvider(name="Groq", litellm_prefix="groq")
        self.assertEqual(self.call_llm._native_litellm_prefix(provider), "groq")


class _HeaderStubResponse:
    """Minimal Response stand-in for the streaming header test."""

    def __init__(self):
        self.pk = 1
        self.status = ResponseStatus.ACTIVE
        self.content = ""
        self.reasoning = ""
        self.tool_calls = []
        self.completion_tokens = 0
        self.prompt_tokens = 0
        self.cached_tokens = 0
        self.reasoning_tokens = 0
        self.finish_reason = ""
        self.time_to_first_token = 0
        self.token_generation_time = 0
        self.reasoning_time = 0
        self.total_time = 0
        self.error_type = ""
        self.error_message = ""

    def save(self, **_kwargs):
        pass


class OpenCodeSessionHeaderTest(TestCase):
    """OpenCode Go requires a stable ``x-opencode-session`` per conversation."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.call_llm = _load_call_llm()

    def _completion_kwargs(self, provider):
        model = SimpleNamespace(
            api_provider=provider,
            provider_model_id="deepseek-v4.1-flash",
            name="DeepSeek V4.1 Flash",
            supports_reasoning=False,
        )
        session_model = SimpleNamespace(pk=42)
        session = SimpleNamespace(model=session_model, aimodel=model)
        query = SimpleNamespace(
            pk=1,
            apikey=None,
            session_version=SimpleNamespace(session=session_model),
            refresh_from_db=lambda: None,
        )
        with mock.patch(
            "server.models.queries.response.Response.objects.create",
            return_value=_HeaderStubResponse(),
        ), mock.patch.object(
            self.call_llm.litellm, "completion", return_value=iter(())
        ) as completion:
            self.call_llm.run_streaming_query(
                session=session,
                tools=[],
                messages=[{"role": "user", "content": "hi"}],
                query=query,
            )
        return completion.call_args.kwargs

    def test_go_provider_gets_stable_session_header(self):
        provider = ApiProvider(
            name="OpenCode Go", slug="opencode-go", url="https://opencode.ai/zen/go/v1"
        )
        kwargs = self._completion_kwargs(provider)
        self.assertEqual(kwargs["extra_headers"]["x-opencode-session"], "agentone-42")
        self.assertEqual(kwargs["extra_headers"]["User-Agent"], "AgentOne/1.0")

    def test_native_prefix_provider_gets_header(self):
        provider = ApiProvider(name="OpenCode Go", litellm_prefix="opencode_go")
        kwargs = self._completion_kwargs(provider)
        self.assertEqual(kwargs["extra_headers"]["x-opencode-session"], "agentone-42")

    def test_other_providers_get_no_opencode_header(self):
        provider = ApiProvider(
            name="Groq", slug="groq", url="https://api.groq.com/openai/v1", litellm_prefix="groq"
        )
        kwargs = self._completion_kwargs(provider)
        self.assertNotIn("extra_headers", kwargs)


class LiteLLMPrefixLoadingTest(TestCase):
    """The loader persists ``litellm_prefix`` from the provider manifest."""

    def test_prefix_persisted_from_manifest(self):
        manifest = Path("/tmp/opencode-test-prefix.yaml")
        manifest.write_text(
            """
providers:
  - name: Prefix Test
    url: https://example.com/v1
    litellm_prefix: groq
  - name: Compat Test
    url: https://example.com/v2
""",
            encoding="utf-8",
        )
        try:
            details = []
            load_providers_manifest(manifest, details)
            self.assertEqual(ApiProvider.objects.get(name="Prefix Test").litellm_prefix, "groq")
            self.assertEqual(ApiProvider.objects.get(name="Compat Test").litellm_prefix, "")
        finally:
            manifest.unlink(missing_ok=True)

    def test_prefix_updated_when_manifest_changes(self):
        manifest = Path("/tmp/opencode-test-prefix-update.yaml")
        manifest.write_text(
            'providers:\n  - name: Prefix Test\n    url: https://example.com/v1\n    litellm_prefix: gemini\n',
            encoding="utf-8",
        )
        try:
            details = []
            load_providers_manifest(manifest, details)
            provider = ApiProvider.objects.get(name="Prefix Test")
            self.assertEqual(provider.litellm_prefix, "gemini")
            manifest.write_text(
                'providers:\n  - name: Prefix Test\n    url: https://example.com/v1\n',
                encoding="utf-8",
            )
            load_providers_manifest(manifest, details)
            provider.refresh_from_db()
            self.assertEqual(provider.litellm_prefix, "")
        finally:
            manifest.unlink(missing_ok=True)