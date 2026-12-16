from __future__ import annotations

from typing import Any

from django.db import models
from django_enum import EnumField

from server.models.base_model import BaseModel
from runtime.observable_keys import id_values, relation_key, row_key


class ResponseStatus(models.TextChoices):
    """Status of an LLM response."""

    ACTIVE = "ACTIVE", "Active"
    WAITING = "WAITING", "Waiting (System Blocked)"
    SUCCESS = "SUCCESS", "Success (Terminal)"
    FAILURE = "FAILURE", "Failure (Terminal)"


class Response(BaseModel):
    """Stores the result of a single LLM query including token usage and timing."""

    query = models.ForeignKey("Query", null=True, on_delete=models.CASCADE, related_name="related_response")

    session = models.ForeignKey("server.SessionModel", on_delete=models.CASCADE, related_name="related_response")
    session_version = models.ForeignKey("server.SessionVersionModel", on_delete=models.CASCADE, related_name="related_response")

    status = EnumField(ResponseStatus, default=ResponseStatus.WAITING, db_index=True)

    # Concrete provider offering used for the call; ``aimodel.model`` is the
    # raw model catalog row.
    aimodel = models.ForeignKey("server.AiModelOffering", null=True, blank=True, on_delete=models.SET_NULL, related_name="related_responses")
    model_name = models.CharField(max_length=512, default="", blank=True)
    provider_name = models.CharField(max_length=512, default="", blank=True)

    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cached_tokens = models.IntegerField(default=0)
    reasoning_tokens = models.IntegerField(default=0)

    time_to_first_token = models.FloatField(default=0)
    token_generation_time = models.FloatField(default=0)
    total_time = models.FloatField(default=0)
    reasoning_time = models.FloatField(default=0)

    tool_calls = models.JSONField(default=list, null=False, blank=True)
    content = models.TextField(default="", null=True, blank=True, max_length=500000)
    reasoning = models.TextField(default="", null=True, blank=True, max_length=500000)
    # Provider-native reasoning metadata harvested from streamed deltas
    # (thinking_blocks with signatures, reasoning_details, observed field).
    # Copied onto the REASONING MessagePart by parse_llm_response.
    native_reasoning: Any = models.JSONField(default=dict, blank=True)

    finish_reason = models.CharField( default="", null=True, blank=True, max_length=5000)

    # Last observed provider error for this response (empty on success).  Kept
    # separate from ``finish_reason`` so the audit trail is machine-readable
    # and the model-health logic can classify failures without re-parsing logs.
    error_type = models.CharField(max_length=64, default="", blank=True, db_index=True)
    error_message = models.TextField(default="", blank=True, max_length=50000)

    class Meta:
        indexes = [
            # Rate-limit window aggregates filter (aimodel, status,
            # created_at) over the full history — without this they scan.
            models.Index(fields=["aimodel", "status", "created_at"], name="resp_aimodel_status_created"),
            # Per-API-key window aggregates have no aimodel prefix to drive
            # the composite above; (status, created_at) lets them range-scan
            # only the current window's rows (see usage_windows.py).
            models.Index(fields=["status", "created_at"], name="resp_status_created"),
        ]

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("query", "session", "session_version"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save the response and optionally recalibrate query token estimates.

        On success, if there is a discrepancy between estimated and actual
        token counts, the query message token estimates are corrected
        proportionally and ``query.tokens`` is set to the authoritative
        backend-reported ``prompt_tokens``.
        """
        from runtime.observable_keys import partial_row_keys
        from server.models.observables import publish_model_event

        super().save(*args, **kwargs)
        if self.status == ResponseStatus.SUCCESS and self.query:
            query = self.query
            estimated_total = query.tokens
            actual_total = self.prompt_tokens
            if estimated_total and actual_total and estimated_total > 0 and actual_total > 0:
                correction_factor = actual_total / estimated_total
                if correction_factor > 1.02 or correction_factor < 0.98:
                    for query_message in query.related_query_messages.all():
                        if not query_message.tokens:
                            continue
                        corrected_tokens = int(round(query_message.tokens * correction_factor))
                        if query_message.tokens != corrected_tokens:
                            query_message.tokens = corrected_tokens
                            query_message.save(update_fields=["tokens"], publish=False)
                            publish_model_event(partial_row_keys(query_message), query_message, "update")

                        for part in query_message.query_message_parts.all():
                            if not part.tokens:
                                continue
                            corrected_tokens = int(round(part.tokens * correction_factor))
                            if part.tokens != corrected_tokens:
                                part.tokens = corrected_tokens
                                part.save(update_fields=["tokens"], publish=False)
                                publish_model_event(partial_row_keys(part), part, "update")
                                
                    # ``query.tokens`` is the authoritative backend count, not
                    # the (rounded) scaled estimate.
                    if query.tokens != actual_total:
                        query.tokens = actual_total
                        query.save(update_fields=["tokens"], publish=False)
                        publish_model_event(partial_row_keys(query), query, "update")
