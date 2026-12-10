from __future__ import annotations

import json
import math
from typing import Any

from cachetools import LRUCache
from django.db import models
from django_enum import EnumField
from jinja2 import BaseLoader, Environment

from server.models.base_model import BaseModel
from server.models.content import GenericContent, IMAGE_TOKEN_ESTIMATE, resolve_generic_content_refs
from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole
from runtime.observable_keys import id_values, relation_key, row_key

_JINJA_ENV = Environment(loader=BaseLoader())
cache = LRUCache(maxsize=100000)


def estimate_openai_tokens(obj: Any) -> int:
    """Estimate tokens for an OpenAI-style message dict/list.

    For text/tool/reasoning content this reproduces the previous heuristic
    (``math.ceil(len(json.dumps(message))/3.8)``) exactly, so compaction and
    history-limiter budgets are unchanged.  ``image_url`` blocks are priced at
    a fixed per-image rate — providers bill per image/detail, not per base64
    character, so counting a raw data URI as text would over-estimate by
    ~350x.
    """
    def _dedupe_image_blocks(item: Any) -> tuple[Any, int]:
        """Replace image_url payloads with a small marker, count image blocks."""
        image_marker = "data:image/[inline]"
        if isinstance(item, dict):
            if item.get("type") == "image_url":
                return {"type": "image_url", "image_url": {"url": image_marker}}, 1
            images = 0
            for key, value in item.items():
                cleaned, imgs = _dedupe_image_blocks(value)
                item[key] = cleaned
                images += imgs
            return item, images
        if isinstance(item, list):
            images = 0
            for index, value in enumerate(item):
                cleaned, imgs = _dedupe_image_blocks(value)
                item[index] = cleaned
                images += imgs
            return item, images
        return item, 0

    clone = json.loads(json.dumps(obj))
    cleaned, image_count = _dedupe_image_blocks(clone)
    text_body = "" if cleaned in (None, "", [], {}) else json.dumps(cleaned)
    return math.ceil(len(text_body) / 3.8) + image_count * IMAGE_TOKEN_ESTIMATE


class QueryMessagePart(BaseModel):
    """A single content part within a query message."""

    
    query_message = models.ForeignKey("server.QueryMessage", on_delete=models.CASCADE, related_name="query_message_parts")
    source_message_part = models.ForeignKey( "server.MessagePart", default=None, null=True, on_delete=models.SET_DEFAULT, related_name="query_message_parts")

    tokens = models.IntegerField(default=None, blank=True, null=True)

    content = models.ForeignKey( GenericContent, default=None, null=True, blank=True, on_delete=models.SET_DEFAULT, related_name="query_message_parts_content")
    template_data = models.ForeignKey( GenericContent, default=None, null=True, blank=True, on_delete=models.SET_DEFAULT, related_name="query_message_parts_template_data")
    content_type = EnumField(MessageContentType, default=MessageContentType.TEXT)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("query_message", "source_message_part"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys
    @property
    def has_toolcalls(self):
        if self.source_message_part and self.source_message_part.tool_call:
            return True
        return False

    def _resolved_content(self) -> tuple[Any, Any, Any, Any]:
        """Return the content fields this part actually renders from.

        Most query parts are built with ``source_message_part`` only and do
        not own a copy of the content (see ``build_llm_context``).  Every
        reader must follow the source or it will see an empty part.
        """
        if self.source_message_part:
            source = self.source_message_part
            return source.content, source.template_data, source.content_type, source.type
        return self.content, self.template_data, self.content_type, None

    def _is_user_toolcall(self, part_type: Any) -> bool:
        """A user TOOLCALL part is a slash command.

        It carries an ``AgentTaskCall`` for the live chat card, but the LLM
        must still see the original command text: ``tool_calls`` is only valid
        on assistant messages.
        """
        if part_type != MessagePartType.TOOLCALL or not self.source_message_part:
            return False
        try:
            return self.query_message.role == MessageRole.USER
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    def _has_tool_call(self, part_type: Any) -> bool:
        return bool(
            part_type == MessagePartType.TOOLCALL
            and self.source_message_part
            and self.source_message_part.tool_call
            and not self._is_user_toolcall(part_type)
        )

    def to_content_blocks(self, fail_on_error: bool = True) -> list[dict[str, Any]]:
        """Render this part as OpenAI content blocks without any DB writes.

        ``to_openai_message`` additionally estimates tokens and caches the
        result.  Read-only callers (e.g. the chat query detail) only need the
        blocks, and must not trigger observable updates by merely viewing them.
        """
        content, template_data, content_type, part_type = self._resolved_content()
        if not content and not self._has_tool_call(part_type):
            return []
        return self._build_message_contents(
            content, content_type, template_data, part_type, fail_on_error
        )

    def to_openai_message(self, fail_on_error: bool = True) -> list[dict[str, Any]]:
        """Convert this part to the OpenAI content-part format.

        Handles TEXT, TEMPLATE, IMAGE, and JSON content types.
        """
        cache_key = f"qmp{self.pk}"
        if item := cache.get(cache_key):
            return item

        content, _template_data, _content_type, part_type = self._resolved_content()
        if not content and not self._has_tool_call(part_type):
            raise ValueError("No content set")

        message_contents = self.to_content_blocks(fail_on_error=fail_on_error)

        if not self.tokens:
            tokens = estimate_openai_tokens(message_contents)
            if self.tokens != tokens:
                self.tokens = tokens
                self.save(update_fields=["tokens"])
        cache[cache_key] = message_contents
        return message_contents

    def _build_message_contents(
        self,
        content: GenericContent,
        content_type: MessageContentType,
        template_data: GenericContent | None,
        part_type: MessagePartType | None,
        fail_on_error: bool,
    ) -> list[dict[str, Any]]:
        """Route content rendering by type."""
        if part_type == MessagePartType.REASONING and self.source_message_part and self.source_message_part.content:
            return [{"type": "reasoning", "text": self.source_message_part.content.get()}]

        if self.source_message_part and part_type == MessagePartType.TOOLCALL and not self._is_user_toolcall(part_type):
            tc = self.source_message_part.tool_call
            if tc:
                # carguments_json stores large strings content-addressed as
                # {"_type": "GenericContent", "pk": ...} (see pack_large_string).
                # The LLM must see the plain values, never the ref dicts.
                try:
                    arguments = resolve_generic_content_refs(tc.carguments_json)
                except Exception:
                    arguments = tc.carguments_json
                return [{
                    "id": f"tc-{tc.pk}",
                    "type": "function",
                    "function": {
                        "name": tc.task_definition.name,
                        "arguments": json.dumps(arguments, default=str),
                    },
                }]

        if content_type == MessageContentType.TEXT:
            return [{"type": "text", "text": content.get()}]

        if content_type == MessageContentType.TEMPLATE:
            try:
                context = template_data.get() if template_data else {}
                text = _JINJA_ENV.from_string(content.get()).render(**context)
                return [{"type": "text", "text": text}]
            except Exception as e:
                if fail_on_error:
                    raise
                return [{"type": "text", "text": f"Error in Template String:{e}\n{content.get()}"}]

        if content_type == MessageContentType.IMAGE:
            return [{"type": "image_url", "image_url": {"url": content.get()}}]

        if content_type == MessageContentType.JSON:
            return [{"type": "text", "text": json.dumps(content.get())}]

        raise ValueError(f"Unknown content type: {content_type}")
