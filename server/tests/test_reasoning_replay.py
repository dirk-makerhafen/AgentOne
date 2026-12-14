"""Reasoning replay is derived per offering, not stored as a DB boolean."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from runtime.reasoning_replay import NO_REPLAY, merge_native_reasoning, reasoning_replay


def _offering(*, interleaved_field="", slug="some-model", prefix="", provider_slug="some-gateway",
              provider_name="Some Gateway", url="https://gateway.example/v1",
              provider_model_id="some-model"):
    model = SimpleNamespace(
        interleaved_field=interleaved_field, slug=slug,
        canonical_id=slug, name=slug,
    )
    provider = SimpleNamespace(
        litellm_prefix=prefix, slug=provider_slug, name=provider_name, url=url,
    )
    return SimpleNamespace(model=model, api_provider=provider, provider_model_id=provider_model_id)


def test_none_offering_never_echoes():
    assert reasoning_replay(None) is NO_REPLAY
    assert not NO_REPLAY.echo


def test_catalog_reasoning_content_field_echoes_and_requires():
    replay = reasoning_replay(_offering(interleaved_field="reasoning_content"))
    assert replay.field == "reasoning_content"
    assert replay.require is True


def test_catalog_reasoning_details_echoes_text_without_require():
    replay = reasoning_replay(_offering(interleaved_field="reasoning_details"))
    assert replay.field == "reasoning_content"
    assert replay.require is False
    assert replay.include_reasoning_details is False  # only via OpenRouter


def test_openrouter_replays_details():
    replay = reasoning_replay(_offering(
        interleaved_field="reasoning_details", prefix="openrouter",
        provider_slug="openrouter", provider_name="OpenRouter",
        url="https://openrouter.ai/api/v1",
    ))
    assert replay.include_reasoning_details is True


def test_deepseek_heuristic_by_provider_url_and_model_id():
    by_url = reasoning_replay(_offering(url="https://api.deepseek.com"))
    assert by_url.field == "reasoning_content" and by_url.require is True
    by_model = reasoning_replay(_offering(slug="deepseek-v3-2"))
    assert by_model.field == "reasoning_content" and by_model.require is True


def test_local_omlx_echoes_without_require():
    replay = reasoning_replay(_offering(
        provider_slug="omlx", provider_name="OMLX", url="http://127.0.0.1:8000/v1",
    ))
    assert replay.field == "reasoning_content" and replay.require is False


def test_native_anthropic_prefix_gets_blocks_not_text():
    replay = reasoning_replay(_offering(
        interleaved_field="reasoning_content", prefix="anthropic",
        provider_slug="anthropic", provider_name="Anthropic",
        url="https://api.anthropic.com/v1",
    ))
    assert replay.field is None
    assert replay.include_thinking_blocks is True
    assert replay.echo is True


def test_native_gemini_prefix_gets_no_scalar_or_details():
    replay = reasoning_replay(_offering(
        interleaved_field="reasoning_details", prefix="gemini",
        provider_slug="google-ai-studio", url="https://generativelanguage.googleapis.com/v1beta",
    ))
    assert replay.field is None
    assert replay.include_reasoning_details is False
    assert replay.echo is False


def test_plain_gateway_model_without_catalog_field_does_not_echo():
    assert reasoning_replay(_offering()) == NO_REPLAY


def test_merge_native_reasoning_assembles_thinking_blocks_by_index():
    native: dict = {}
    merge_native_reasoning(native, {"thinking_blocks": [
        {"index": 0, "type": "thinking", "thinking": "hel", "signature": ""},
    ]})
    merge_native_reasoning(native, {"thinking_blocks": [
        {"index": 0, "thinking": "lo", "signature": "sig123"},
    ]})
    merge_native_reasoning(native, {"reasoning_details": [{"type": "encrypted", "data": "x"}]})
    merge_native_reasoning(native, {"provider_specific_fields": {"reasoning_content": "abc"}})
    assert native["thinking_blocks"] == [
        {"index": 0, "type": "thinking", "thinking": "hello", "signature": "sig123"}
    ]
    assert native["reasoning_details"] == [{"type": "encrypted", "data": "x"}]
    assert native["provider_specific_fields"] == {"reasoning_content": "abc"}


def test_loader_model_defaults_extracts_interleaved_field():
    from registry.loader.load_providers_json import _model_defaults

    defaults = _model_defaults([{
        "name": "DeepSeek V3.2", "reasoning": True,
        "interleaved": {"field": "reasoning_content"},
    }])
    assert defaults["interleaved_field"] == "reasoning_content"
    assert "requires_reasoning_echo" not in defaults
    assert _model_defaults([{"name": "Plain"}])["interleaved_field"] == ""


@pytest.mark.django_db
def test_query_message_echoes_reasoning_and_native_blocks():
    from server.models.agents.agent import AgentModel
    from server.models.agents.agent_version import AgentVersionModel
    from server.models.enums.message_enums import (
        MessageContentType, MessagePartType, MessageRole,
    )
    from server.models.message import Message
    from server.models.queries.query import Query
    from server.models.queries.query_message import QueryMessage
    from server.models.sessions.session import SessionModel
    from server.models.sessions.session_version import SessionVersionModel
    from runtime.reasoning_replay import ReasoningReplay

    agent = AgentModel.objects.create(name="replay-agent")
    version = AgentVersionModel.objects.create(agent=agent, version_number=1)
    session = SessionModel.objects.create(name="replay-session")
    sv = SessionVersionModel.objects.create(
        session=session, agent=agent, pinned_agent_version=version, version_number=1,
    )
    message = Message.objects.create(
        role=MessageRole.ASSISTANT, session=session, session_version=sv,
    )
    message.add_part(
        type=MessagePartType.REASONING, content_type=MessageContentType.TEXT,
        content="thinking hard",
        native={
            "thinking_blocks": [{"type": "thinking", "thinking": "thinking hard", "signature": "s"}],
            "reasoning_field": "reasoning_content",
        },
    )
    message.add_part(
        type=MessagePartType.MESSAGE, content_type=MessageContentType.TEXT, content="answer",
    )
    query = Query.objects.create(session=session, session_version=sv)
    qmessage = QueryMessage.objects.create(role=MessageRole.ASSISTANT, query=query)
    qmessage.add_part(source_message_part=message.parts.get(type=MessagePartType.REASONING))
    qmessage.add_part(source_message_part=message.parts.get(type=MessagePartType.MESSAGE))

    payload = qmessage.to_openai_message(replay=ReasoningReplay(
        field="reasoning_content", require=True, include_thinking_blocks=True,
    ))
    assert payload["reasoning_content"] == "thinking hard"
    assert payload["thinking_blocks"][0]["signature"] == "s"

    # Default (no replay policy): nothing reasoning-shaped leaks out.
    plain = qmessage.to_openai_message()
    assert "reasoning_content" not in plain
    assert "thinking_blocks" not in plain

    # Explicit empty policy: the field observed on the stream is replayed,
    # but opaque blocks are not (target did not ask for them).
    from runtime.reasoning_replay import NO_REPLAY

    observed = qmessage.to_openai_message(replay=NO_REPLAY)
    assert observed["reasoning_content"] == "thinking hard"
    assert "thinking_blocks" not in observed

    # Require-without-reasoning still sends the placeholder field.
    bare = query.add_message(
        role=MessageRole.ASSISTANT, content_type=MessageContentType.TEXT, content="hi",
    )
    bare_payload = bare.to_openai_message(replay=ReasoningReplay(
        field="reasoning_content", require=True,
    ))
    assert bare_payload["reasoning_content"] == " "
