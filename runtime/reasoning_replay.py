"""Reasoning-replay policy: how (and whether) prior reasoning goes back to an offering.

Derived per offering, replacing the old hand-set ``requires_reasoning_echo``
boolean (which nothing in the catalog populated).  The inputs, mirroring how
LiteLLM/OpenCode decide:

* the raw model's catalog ``interleaved_field`` (models.dev ``interleaved.field``,
  e.g. ``reasoning_content`` for DeepSeek/GLM/Kimi, ``reasoning_details`` for
  MiniMax-style structured details), and
* the provider shape: native LiteLLM prefixes (``anthropic``/``openai``/``gemini``)
  are handled by LiteLLM's own transforms — Anthropic wants signed
  ``thinking_blocks``, Gemini wants thought signatures, OpenAI wants encrypted
  reasoning items — so plaintext echo is only emitted on generic
  OpenAI-compatible endpoints (no native prefix), and
* an OpenCode-style heuristic fallback: DeepSeek by provider slug/name/URL or
  model id always requires ``reasoning_content`` on every assistant message;
  local MLX servers (OMLX) re-wrap ``reasoning_content`` in their chat template.

Everything is duck-typed and defensive: unknown attributes (``None``, test
doubles) simply yield :data:`NO_REPLAY`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Scalar assistant-message fields that can carry reasoning text on replay.
SCALAR_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")

#: Native prefixes whose LiteLLM transform handles reasoning itself; AgentOne
#: must not send them a plaintext ``reasoning_content`` field.
_NATIVE_PREFIXES = {"anthropic", "openai", "gemini", "azure", "bedrock", "vertex_ai", "vertexai"}
_ANTHROPIC_PREFIXES = {"anthropic"}
_OPENROUTER_PREFIXES = {"openrouter"}


@dataclass(frozen=True)
class ReasoningReplay:
    """Replay decision for one offering."""

    #: Scalar field to echo reasoning text under, or ``None`` for no text echo.
    field: str | None = None
    #: Send ``field`` (empty when absent) on *every* assistant message.
    require: bool = False
    #: Replay stored signed Anthropic ``thinking_blocks``.
    include_thinking_blocks: bool = False
    #: Replay stored OpenRouter ``reasoning_details``.
    include_reasoning_details: bool = False

    @property
    def echo(self) -> bool:
        """Whether reasoning parts must survive into the LLM context at all."""
        return bool(self.field or self.include_thinking_blocks or self.include_reasoning_details)


NO_REPLAY = ReasoningReplay()


def _str_attr(obj: Any, name: str) -> str:
    value = getattr(obj, name, "")
    return value if isinstance(value, str) else ""


def _contains(needles: list[str], *haystacks: str) -> bool:
    return any(needle and needle in haystack.lower() for haystack in haystacks for needle in needles)


def reasoning_replay(offering: Any) -> ReasoningReplay:
    """Return the :class:`ReasoningReplay` for an offering (or raw model)."""
    if offering is None:
        return NO_REPLAY
    raw = getattr(offering, "model", None) or offering

    provider = getattr(offering, "api_provider", None)
    prefix = _str_attr(provider, "litellm_prefix").lower()
    provider_slug = _str_attr(provider, "slug")
    provider_name = _str_attr(provider, "name")
    provider_url = _str_attr(provider, "url")

    interleaved = _str_attr(raw, "interleaved_field").strip().lower()
    model_ids = [
        _str_attr(raw, "slug"), _str_attr(raw, "canonical_id"), _str_attr(raw, "name"),
        _str_attr(offering, "provider_model_id"),
    ]

    is_deepseek = _contains(["deepseek"], provider_slug, provider_name, provider_url, *model_ids)
    is_omlx = _contains(["omlx", "mlx"], provider_slug, provider_name, provider_url)
    is_openrouter = prefix in _OPENROUTER_PREFIXES or _contains(
        ["openrouter"], provider_slug, provider_name, provider_url
    )
    is_anthropic_native = prefix in _ANTHROPIC_PREFIXES or _contains(
        ["anthropic"], provider_slug, provider_url
    )
    native_transform = prefix in _NATIVE_PREFIXES

    include_thinking_blocks = is_anthropic_native
    # ``reasoning_details`` replay is an OpenRouter-shaped vehicle; native
    # transforms (e.g. Gemini) must not receive it as an unknown field.
    include_reasoning_details = is_openrouter

    if interleaved in SCALAR_FIELDS:
        field: str | None = interleaved
        require = interleaved == "reasoning_content"
    elif interleaved == "reasoning_details":
        # Structured-details models (MiniMax split mode): details are the
        # replay vehicle; text still goes out as reasoning_content for
        # native/generic endpoints that accept it.
        field = "reasoning_content"
        require = False
    elif is_deepseek:
        field, require = "reasoning_content", True
    elif is_omlx:
        field, require = "reasoning_content", False
    else:
        field, require = None, False

    if native_transform and not is_openrouter:
        # LiteLLM's native transforms drop/convert a plaintext field (and
        # Anthropic would reject unsigned text as a thinking block); only
        # the opaque blobs are replayed there.
        field = None
        require = False

    if is_deepseek and not native_transform and prefix not in _OPENROUTER_PREFIXES:
        require = True

    return ReasoningReplay(
        field=field,
        require=require,
        include_thinking_blocks=include_thinking_blocks,
        include_reasoning_details=include_reasoning_details,
    )


def merge_native_reasoning(native: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    """Merge one streamed delta's native reasoning metadata into ``native``.

    Harvests what LiteLLM exposes on streaming deltas: Anthropic
    ``thinking_blocks`` (merged by index, concatenating text, keeping the
    latest signature), OpenRouter ``reasoning_details`` (last non-empty list
    wins), ``provider_specific_fields`` and bare thought/thinking signatures.
    Returns the mutated dict.
    """
    if not isinstance(delta, dict):
        return native

    blocks = delta.get("thinking_blocks")
    if isinstance(blocks, list) and blocks:
        stored = native.setdefault("thinking_blocks", [])
        for block in blocks:
            if not isinstance(block, dict):
                continue
            index = block.get("index")
            target = None
            if isinstance(index, int) and 0 <= index < len(stored):
                target = stored[index]
            elif stored and "signature" not in block and not block.get("type"):
                target = stored[-1]
            if target is None:
                target = dict(block)
                if isinstance(index, int):
                    while len(stored) <= index:
                        stored.append({})
                    stored[index] = target
                else:
                    stored.append(target)
                continue
            for key in ("thinking", "text"):
                if block.get(key):
                    target[key] = str(target.get(key, "")) + str(block[key])
            for key in ("signature", "type"):
                if block.get(key):
                    target[key] = block[key]

    details = delta.get("reasoning_details")
    if isinstance(details, list) and details:
        native["reasoning_details"] = details

    fields = delta.get("provider_specific_fields")
    if isinstance(fields, dict) and fields:
        merged = dict(native.get("provider_specific_fields") or {})
        merged.update(fields)
        native["provider_specific_fields"] = merged

    for key in ("thought_signature", "thinking_signature"):
        if delta.get(key):
            native[key] = delta[key]

    return native
