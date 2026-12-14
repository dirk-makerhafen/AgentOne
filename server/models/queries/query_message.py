from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache
from django.db import models
from django_enum import EnumField
from jinja2 import BaseLoader, Environment

from server.models.base_model import BaseModel
from server.models.content import GenericContent
from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole
from server.models.message import Message, MessagePart
from server.models.queries.query_message_part import QueryMessagePart, estimate_openai_tokens
from runtime.tool_result_budget import persist_tool_result
from runtime.observable_keys import id_values, relation_key, row_key
if TYPE_CHECKING:
    from server.models.tasks.agent_task_call import AgentTaskCall

cache = LRUCache(maxsize=50000)


def _tool_call_owner_session(tool_call: Any, query: Any) -> Any | None:
    """Return the runtime session that originally owned *tool_call*.

    The saved-output path is part of the prompt, so it must not follow the
    session that happens to render the query: parent and fork queries both
    render the same tool call and must produce byte-identical pointers.
    """
    for candidate in (
        getattr(tool_call, "session_version", None),
        getattr(tool_call, "session", None),
        getattr(query, "session_version", None),
    ):
        if candidate is None:
            continue
        get_runtime = getattr(candidate, "get_runtime", None)
        if callable(get_runtime):
            try:
                return get_runtime()
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        # Some lightweight stand-ins (tests/helpers) are runtime-like without
        # exposing ``get_runtime``; a ``model`` pointer is the safe signal.
        if getattr(candidate, "model", None) is not None:
            return candidate
    return None


def _persist_tool_content(tool_content: Any, tool_call: Any, query: Any) -> Any:
    """Persist oversized tool text before it becomes an LLM tool message."""
    runtime_session = _tool_call_owner_session(tool_call, query)
    tool_definition = getattr(
        getattr(tool_call.task_definition_version, "task_definition", None), "name", "tool"
    )
    persist_kwargs = {
        "tool_name": str(tool_definition or "tool"),
        "tool_call_id": f"tc-{tool_call.pk}",
        "session": runtime_session,
    }
    if isinstance(tool_content, str):
        return persist_tool_result(tool_content, **persist_kwargs)
    if isinstance(tool_content, list):
        for part in tool_content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                part["text"] = persist_tool_result(part["text"], **persist_kwargs)
    return tool_content


class QueryMessage(BaseModel):
    """A single message within a query, containing one or more parts."""

    query = models.ForeignKey("server.Query", on_delete=models.CASCADE, related_name="related_query_messages")
    source_message = models.ForeignKey("server.Message",on_delete=models.SET_DEFAULT,related_name="related_query_messages",default=None,null=True)
    role = EnumField(MessageRole, default=None)
    tokens = models.IntegerField(default=None, blank=True, null=True)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("query", "source_message"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys
    @property
    def has_toolcalls(self):
        # pk order == part creation order (explicit: DB gives no guarantee).
        for part in self.query_message_parts.order_by("pk"):
            if part.has_toolcalls:
                return True
        return False

    def add_part(self, content_type: MessageContentType | None = None, content: Any = None, template_data: Any = None, source_message_part: MessagePart | None = None,) -> QueryMessagePart:
        """Add a part to this query message.

        Either provide ``source_message_part`` (copied) or provide
        ``content_type`` / ``content`` / ``template_data``.
        """
        if source_message_part:
            if content_type or content or template_data:
                raise Exception(
                    "Set either source_message_part or content_type,content,template_data"
                )
            return QueryMessagePart.objects.create(
                query_message=self, source_message_part=source_message_part
            )

        if not content_type or not content:
            raise Exception(
                "Set either content_type, content or source_message_part"
            )

        if content is not None and not isinstance(content, GenericContent):
            if content_type == MessageContentType.IMAGE:
                content = GenericContent.from_image(content)
            elif content_type in (MessageContentType.TEMPLATE, MessageContentType.TEXT):
                content = GenericContent.from_text(content)
            elif content_type == MessageContentType.JSON:
                content = GenericContent.from_data(content)
            else:
                raise Exception(f"unknown content type {content_type}")

        if template_data is not None and not isinstance(template_data, GenericContent):
            template_data = GenericContent.from_data(template_data)

        return QueryMessagePart.objects.create(
            query_message=self,
            content_type=MessageContentType[content_type.upper()],
            content=content,
            template_data=template_data,
            source_message_part=source_message_part,
        )

    def to_openai_message(self, requires_reasoning_echo: bool | Any = False, fail_on_error: bool = True, replay: Any = None) -> dict[str, Any] | list[dict[str, Any]]:
        """Convert this query message to the OpenAI message format.

        ``replay`` is a :class:`runtime.reasoning_replay.ReasoningReplay`
        derived (by ``Query.to_openai_message``) for the target offering.
        The legacy boolean positional form still works: ``True`` echoes
        reasoning text as ``reasoning_content``, ``False`` drops it.
        """
        from runtime.reasoning_replay import NO_REPLAY, SCALAR_FIELDS, ReasoningReplay

        explicit_replay = replay is not None or isinstance(requires_reasoning_echo, ReasoningReplay)
        if replay is None:
            replay = requires_reasoning_echo if isinstance(requires_reasoning_echo, ReasoningReplay) else (
                ReasoningReplay(field="reasoning_content") if requires_reasoning_echo else NO_REPLAY
            )
        if self.role == MessageRole.INFO:
            raise ValueError("INFO messages are UI-only and must never reach the LLM context")
        cache_key = f"{self.pk}{replay!r}:{explicit_replay}"
        if item := cache.get(cache_key):
            return item

        content_parts: list[dict[str, Any]] = []
        reasoning_parts: list[str] = []
        native_thinking_blocks: list[Any] = []
        native_reasoning_details: list[Any] = []
        observed_field: str | None = None
        tool_call_dicts: list[dict[str, Any]] = []
        tool_call_objects: list[AgentTaskCall] = []
        has_user_toolcall = False

        # pk order == part creation order (explicit: DB gives no guarantee).
        for part in self.query_message_parts.order_by("pk"):
            part_contents = part.to_openai_message(fail_on_error=fail_on_error)
            if part.source_message_part and part.source_message_part.type == MessagePartType.TOOLCALL:
                # User slash commands carry a call for the live chat card, but
                # stay text in the prompt (tool_calls is assistant-only).
                if self.role != MessageRole.USER and part.source_message_part.tool_call:
                    tool_call_dicts.extend(part_contents)
                    tool_call_objects.append(part.source_message_part.tool_call)
                else:
                    has_user_toolcall = True
                    content_parts.extend(part_contents)
            elif part.source_message_part and part.source_message_part.type == MessagePartType.REASONING:
                if part.source_message_part.content:
                    reasoning_parts.extend([pc.get("text", "") for pc in part_contents if pc.get("type", "") == "reasoning"])
                native = part.source_message_part.native or {}
                if isinstance(native, dict):
                    if isinstance(native.get("thinking_blocks"), list):
                        native_thinking_blocks.extend(native["thinking_blocks"])
                    if isinstance(native.get("reasoning_details"), list):
                        native_reasoning_details.extend(native["reasoning_details"])
                    seen_field = native.get("reasoning_field")
                    if observed_field is None and isinstance(seen_field, str) and seen_field in SCALAR_FIELDS:
                        observed_field = seen_field
            else:
                content_parts.extend(part_contents)

        # Last line of defence: build_llm_context drops cancelled / unresolved
        # tool calls when it assembles the Query, but other construction paths
        # exist.  Filter the assistant `tool_calls` entries and their tool
        # responses together so the pair stays valid.  Never fall back to a
        # partial result — the model must not act on a call that never finished.
        # Exception failures are the one visible failure: their tool response
        # carries the recorded exception plus a framework-bug hint instead of
        # a result (see AgentTaskCall.exception_prompt_payload).
        ready_tool_ids = {
            f"tc-{tc.pk}" for tc in tool_call_objects if tc.is_prompt_visible()
        }

        if self.role == "tool" and tool_call_objects:
            tool_messages: list[dict[str, Any]] = []
            for tc in tool_call_objects:
                tool_id = f"tc-{tc.pk}"
                if tool_id not in ready_tool_ids:
                    continue
                if tc.is_prompt_ready():
                    result: Any = tc.get_result()
                else:
                    result = tc.exception_prompt_payload()
                # Layer 2: persist a single oversized result. The whole-turn
                # budget is enforced later in Query.to_openai_message().
                tool_content = _persist_tool_content(
                    self._build_tool_message_content(result), tc, self.query
                )
                tool_messages.append({
                    "role": "tool",
                    "tool_call_id": tool_id,
                    "content": tool_content,
                })
            if not tool_messages:
                return None
            message: dict[str, Any] | list[dict[str, Any]] = (
                tool_messages[0] if len(tool_messages) == 1 else tool_messages
            )

        elif self.role == "tool":
            merged = self._merge_text_parts(content_parts)
            if isinstance(merged, str):
                merged = f"USER TOOLCALL RESPONSE: {merged}"
            else:
                merged.insert(0, {"type": "text", "text": "USER TOOLCALL RESPONSE: "})
            message: dict[str, Any] = {"role": MessageRole.ASSISTANT, "content": merged}

        else:
            merged = self._merge_text_parts(content_parts)
            message: dict[str, Any] = {"role": self.role, "content": merged}
            if has_user_toolcall:
                if isinstance(merged, str):
                    message["content"] = f"USER TOOLCALL: {merged}"
                elif isinstance(merged, list):
                    message["content"] = [{"type": "text", "text": "USER TOOLCALL: "}] + merged
            if tool_call_dicts:
                ready_tool_calls = [
                    tool_call for tool_call in tool_call_dicts
                    if tool_call.get("id") in ready_tool_ids
                ]
                if ready_tool_calls:
                    message["tool_calls"] = ready_tool_calls
        # Reasoning replay (runtime/reasoning_replay): scalar text echo under
        # the derived field, a placeholder on every assistant message when the
        # target requires it (DeepSeek thinking + tools), and verbatim opaque
        # blobs (signed thinking_blocks / reasoning_details) when allowed.
        if self.role == MessageRole.ASSISTANT and isinstance(message, dict):
            field = replay.field
            if (
                field is None and explicit_replay and observed_field
                and not replay.include_thinking_blocks and not replay.include_reasoning_details
            ):
                field = observed_field
            if field and (reasoning_parts or replay.require):
                message[field] = "".join(reasoning_parts) if reasoning_parts else " "
            if replay.include_thinking_blocks and native_thinking_blocks:
                message["thinking_blocks"] = native_thinking_blocks
            if replay.include_reasoning_details and native_reasoning_details:
                message["reasoning_details"] = native_reasoning_details

        if not self.tokens:
            """Rough token estimate token counts"""
            token_count = estimate_openai_tokens(message)
            if self.tokens != token_count:
                self.tokens = token_count
                self.save(update_fields=["tokens"])

        cache[cache_key] = message
        return message

    def _merge_text_parts(self, parts: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
        """Merge adjacent text parts, prepend prefix, append postfix."""

        if not parts:
            return ""

        merged = [parts[0]]
        for part in parts[1:]:
            if merged[-1]["type"] == part["type"] == "text":
                merged[-1]["text"] += part["text"]
            else:
                merged.append(part)

        if len(merged) == 1 and merged[0]["type"] == "text":
            return merged[0]["text"]
        return merged

    def _serialize_result(self, data: Any) -> str:
        """JSON-serialise a tool result, handling Message / Path model references."""
        def _walk(obj: Any) -> Any:
            if obj is None or isinstance(obj, (str, int, float, bool)):
                return obj
            if isinstance(obj, dict):
                return {k: _walk(v) for k, v in obj.items()}
            if isinstance(obj, (list, set, tuple)):
                return type(obj)(_walk(item) for item in obj)
            if isinstance(obj, Message):
                # pk order == part creation order (explicit: DB gives no guarantee).
                return "".join(
                    part.to_string()
                    for part in obj.parts.filter(type=MessagePartType.MESSAGE).order_by("pk")
                )
            if isinstance(obj, Path):
                return obj.as_posix()
            raise TypeError(f"Cannot serialize {type(obj).__name__}")
        return json.dumps(_walk(data))

    def _build_tool_message_content(self, result: Any) -> str | list[dict[str, Any]]:
        """Serialise a tool result, inlining any base64 image data URIs.

        Tools such as ``filesystem.read_image`` return a dict carrying an
        ``image`` key with a ``data:image/...`` URI.  Those are emitted as
        OpenAI-style ``image_url`` content blocks next to the JSON text so the
        vision LLM actually sees the image (a raw data URI dumped into the text
        would render as a useless base64 blob).  The truncated-text protection
        is applied to the textual part only.
        """
        image_urls: list[str] = []
        display = result
        if isinstance(result, dict):
            display = dict(result)
            for key, value in list(display.items()):
                if isinstance(value, str) and value.startswith("data:image/"):
                    image_urls.append(value)
                    display[key] = "[inline image — see image_url content block]"

        # Large textual results are handled by runtime.tool_result_budget:
        # the full result is persisted to the session cache and replaced by a
        # short preview. Doing the old inline head/tail cut here would lose the
        # data we now want to save.
        tool_response_string = self._serialize_result(display)

        if not image_urls:
            return tool_response_string
        return [
            {"type": "text", "text": tool_response_string},
            *({"type": "image_url", "image_url": {"url": uri}} for uri in image_urls),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        super().save(*args, **kwargs)
