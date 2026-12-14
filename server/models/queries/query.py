from __future__ import annotations

from typing import Any

from cachetools import LRUCache
from django.db import models
from django_enum import EnumField
from sortedm2m.fields import SortedManyToManyField

from server.models.base_model import BaseModel
from server.models.enums.message_enums import MessageContentType, MessagePartType, MessageRole
from server.models.message import Message
from server.models.queries.query_message import QueryMessage
from server.models.queries.query_message_part import estimate_openai_tokens
from runtime.tool_result_budget import enforce_turn_budget
from runtime.observable_keys import id_values, relation_key, row_key


cache = LRUCache(maxsize=10000)


def _resync_tokens_after_spill(message_owners: list[tuple[dict[str, Any], QueryMessage]]) -> int:
    """Recount tokens after tool messages were replaced by spill previews."""
    owners: dict[int, QueryMessage] = {}
    owner_tokens: dict[int, int] = {}
    for msg, owner in message_owners:
        owners.setdefault(owner.pk, owner)
        owner_tokens[owner.pk] = owner_tokens.get(owner.pk, 0) + estimate_openai_tokens(msg)
    for pk, owner in owners.items():
        if owner.tokens != owner_tokens[pk]:
            owner.tokens = owner_tokens[pk]
            owner.save(update_fields=["tokens"])
    return sum(owner_tokens.values())


def _tool_call_owner_session(tool_call_id: str, fallback: Any) -> Any:
    """Resolve the session that produced one tool message.

    Layer 3 only sees the rendered tool dict, but ``tool_call_id`` is
    deterministic (``tc-<AgentTaskCall.pk>``). Looking up the call lazily keeps
    a fork's aggregate spill on the original session path, matching the parent
    prompt byte-for-byte. Any lookup failure degrades to the rendering session.
    """
    raw = str(tool_call_id or "")
    if not raw.startswith("tc-") or not raw[3:].isdigit():
        return fallback
    try:
        from server.models.tasks.agent_task_call import AgentTaskCall  # pylint: disable=import-outside-toplevel

        call = AgentTaskCall.objects.select_related("session_version__session", "session").get(pk=int(raw[3:]))
        for candidate in (call.session_version, call.session):
            get_runtime = getattr(candidate, "get_runtime", None)
            if callable(get_runtime):
                return get_runtime()
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return fallback


def _apply_turn_budget(messages: list[dict[str, Any]], session: Any) -> bool:
    """Enforce the aggregate tool budget; return True when anything changed."""
    tool_messages = [
        m for m in messages
        if isinstance(m, dict) and m.get("role") == MessageRole.TOOL
    ]
    if not tool_messages:
        return False
    before = [m.get("content") for m in tool_messages]

    def owner_for(message: dict[str, Any]) -> Any:
        return _tool_call_owner_session(str(message.get("tool_call_id") or ""), session)

    enforce_turn_budget(tool_messages, session=session, session_for_message=owner_for)
    return any(m.get("content") != content for m, content in zip(tool_messages, before))


class QueryStatus(models.TextChoices):
    """Status of an LLM query."""

    ACTIVE = "ACTIVE", "Active"
    WAITING = "WAITING", "Waiting (System Blocked)"
    SUCCESS = "SUCCESS", "Success (Terminal)"
    FAILURE = "FAILURE", "Failure (Terminal)"
    RATE_LIMITED = "RATE_LIMITED", "Rate Limited (Terminal)"


class Query(BaseModel):
    """Represents a single LLM query including its message history."""


    apikey = models.ForeignKey(  "server.ApiKey",  null=True,  on_delete=models.SET_NULL,  related_name="related_queries",  blank=True)
    session = models.ForeignKey(  "server.SessionModel",  null=False,  on_delete=models.CASCADE,  related_name="related_queries")
    session_version = models.ForeignKey(  "server.SessionVersionModel",  null=False,  on_delete=models.CASCADE,  related_name="related_queries")
    trigger_message = models.ForeignKey(  "server.Message",  null=True,  blank=True,  on_delete=models.CASCADE,  related_name="related_queries")
    status = EnumField(QueryStatus, default=QueryStatus.WAITING, db_index=True)
    tokens = models.IntegerField(default=None, blank=True, null=True)

    class Meta:
        indexes = [
            # Per-key ACTIVE census (parallel caps / key load) filters
            # (apikey, status) on every admission check.
            models.Index(fields=["apikey", "status"], name="query_apikey_status_idx"),
        ]

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("session", "session_version", "trigger_message"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys
    @property
    def response(self):
        """Return the related Response for this query."""
        return self.related_response  # pyright: ignore[reportAttributeAccessIssue]

    def add_message(  self,  role: str,  content_type: MessageContentType | None = None,  content: Any = None,  template_data: Any = None,  source_message: Message | None = None) -> QueryMessage:
        """Add a message to this query.

        Either provide ``source_message`` (copies its parts) or provide
        ``content_type`` / ``content`` / ``template_data`` directly.
        """
        if source_message:
            if content_type or content or template_data:
                raise Exception(
                    "Set either source_message or content_type,content,template_data"
                )
            query_message = QueryMessage.objects.create(role=role, query=self, source_message=source_message)
            # pk order == part creation order; explicit so prompt bytes are
            # deterministic (no ORDER BY guarantee from the DB, esp. MySQL).
            for part in source_message.parts.order_by("pk"):
                if part.type not in [MessagePartType.MESSAGE, MessagePartType.TOOLCALL]:
                    continue
                _ = query_message.add_part(source_message_part=part)
            return query_message

        if not content_type or content is None:
            raise Exception(
                "Set either content_type, content or source_message_part"
            )

        query_message = QueryMessage.objects.create(role=role, query=self)
        _ = query_message.add_part(
            content_type=content_type, content=content, template_data=template_data
        )
        return query_message

    def to_openai_message(self) -> list[dict[str, Any]]:
        """Convert all query messages to the OpenAI message format."""
        messages: list[dict[str, Any]] = []
        tokens = 0
        related_query_messages = getattr(self, "related_query_messages", None)
        if not related_query_messages:
            return []

        runtime_session = self.session_version.get_runtime()
        aimodel = runtime_session.aimodel
        from runtime.reasoning_replay import reasoning_replay

        replay = reasoning_replay(aimodel)
        cache_key = f"{self.pk}{replay!r}"
        if item := cache.get(cache_key):
            return item

        # pk order == message creation order, which is the prompt order
        # (build_llm_context creates head-to-tail). Explicit ORDER BY:
        # related-manager iteration order is undefined per SQL.
        message_owners: list[tuple[dict[str, Any], QueryMessage]] = []
        for message in related_query_messages.order_by("pk"):
            message: QueryMessage
            try:
                qm = message.to_openai_message(replay=replay)
                if qm is None:
                    continue
                if isinstance(qm, list):
                    for m in qm:
                        messages.append(m)
                        message_owners.append((m, message))
                else:
                    messages.append(qm)
                    message_owners.append((qm, message))
                tokens += message.tokens if message.tokens else 0
            except Exception as e:
                print("Failed to_openai_message", message)
                raise e

        # Layer 3: many medium results can fit individually but overflow the
        # turn together. Spill the largest until the turn fits.
        if _apply_turn_budget(messages, runtime_session):
            # Token counts were computed before the spill; recompute them so
            # the cached Query.tokens reflects what the provider actually sees.
            tokens = _resync_tokens_after_spill(message_owners)

        if self.tokens != tokens:
            self.tokens = tokens
            self.save()
        cache[cache_key] = messages
        return messages

    def save(self, *args: Any, **kwargs: Any) -> None:
        super().save(*args, **kwargs)
