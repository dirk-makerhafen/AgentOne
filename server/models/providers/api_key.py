"""API Key model — per-key rate limits and usage tracking."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db import models
from django.db.models import Sum
from django.utils import timezone

from server.models.base_model import BaseModel
from server.models.enums.provider_enums import HealthStatus
from server.models.providers.health import HealthTrackedModel
from server.models.providers.status import (
    recent_query_error_stats,
    status_summary as _status_summary,
)
from server.models.queries.response import Response
from runtime.observable_keys import id_values, relation_key, row_key


# Cooldown defaults (seconds) for provider rate-limits (429/503) that carry
# no explicit retry delay.
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60
"""Sane default when a 429/503 arrives without a retry delay (dosage 429s)."""

QUOTA_EXHAUSTED_COOLDOWN_SECONDS = 3600
"""Long default when the limit reads like quota exhaustion (no retry will help
until the window resets — e.g. OpenCode Zen's daily quota)."""

MAX_COOLDOWN_SECONDS = 3600
"""Ceiling for the escalating backoff (1 hour)."""

QUOTA_REASON_PATTERNS = ("quota", "insufficient", "resource exhausted", "daily limit", "exceeded your daily")



class ApiKey(HealthTrackedModel, BaseModel):  # pylint: disable=too-many-instance-attributes
    """An API key for a provider, with independent rate-limit tracking."""

    OBSERVABLE_EXCLUDED_FIELDS = frozenset({"key"})


    api_provider = models.ForeignKey("server.ApiProvider", on_delete=models.CASCADE, related_name="api_keys")
    comment = models.CharField(max_length=512, default="", null=True)
    key = models.CharField(max_length=512)
    enabled = models.BooleanField(default=True)

    # Spend budget for this key.  Only the indicator is implemented so far:
    #    -1 = no budget configured (the default for existing keys)
    #     0 = free endpoints only — the "free usage key" marker
    #    >0 = reserved for future budget enforcement
    budget = models.IntegerField(default=-1)

    # 0 = unlimited
    limit_request_per_day = models.IntegerField(default=0)
    limit_request_per_minute = models.IntegerField(default=0)
    limit_tokens_per_day = models.IntegerField(default=0)
    limit_tokens_per_minute = models.IntegerField(default=0)

    # Provider-imposed cooldown.  When a provider returns a 429 with a retry
    # delay (e.g. Google's ``RetryInfo.retryDelay``), the end of the wait is
    # stored here so the rate limiter skips this key until then instead of
    # hammering it.  ``None`` means no active cooldown.
    rate_limit_until = models.DateTimeField(default=None, null=True, blank=True)

    # Consecutive 429 hits since the last success (or cooldown reset).  Drives
    # escalating backoff: each new 429 after an ``rate_limit_until`` that has
    # already passed (re-slammed while still throttling) multiplies the wait.
    rate_limit_hits = models.IntegerField(default=0)

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for value in id_values(self, previous, "api_provider"):
            keys.append(relation_key(self, "api_provider", value))
        return keys
    @property
    def is_free_only(self) -> bool:
        """Whether this key may only call free endpoints (budget == 0)."""
        return self.budget == 0

    @property
    def label(self) -> str:
        """Short human-readable name: the comment, else the key id."""
        return self.comment or f"key {self.pk}"

    @property
    def total_llm_queries(self) -> int:
        """Total number of queries made through this API key."""
        return self.related_queries.count()

    @property
    def total_prompt_tokens(self) -> int:
        """Total prompt tokens consumed across all responses for this key."""
        result = Response.objects.filter(query__apikey=self).aggregate(
            total=Sum("prompt_tokens")
        )["total"]
        return result or 0

    @property
    def total_completion_tokens(self) -> int:
        """Total completion tokens consumed across all responses for this key."""
        result = Response.objects.filter(query__apikey=self).aggregate(
            total=Sum("completion_tokens")
        )["total"]
        return result or 0

    @property
    def queries(self):
        """Return the related Query queryset for this API key."""
        return self.related_queries  # pyright: ignore[reportAttributeAccessIssue]

    def save(self, *args, **kwargs) -> None:
        """Persist the key and clear a stale provider-wide auth verdict.

        A provider is marked ``AUTH_ERROR`` only when every key failed auth.
        Adding/re-enabling a key invalidates that verdict immediately, so the
        provider does not keep showing (and blocking) an obsolete auth error
        until the next successful call.  Health-only saves are skipped to avoid
        redundant writes while recording a failure.
        """
        super().save(*args, **kwargs)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "enabled" not in update_fields:
            return
        if not self.enabled:
            return
        provider = self.api_provider
        if (
            provider is not None
            and provider.status == HealthStatus.AUTH_ERROR
            and not provider.all_enabled_keys_auth_failed()
        ):
            provider.clear_health()

    def record_provider_cooldown(self, retry_after_seconds: float | None, *, reason: str = "") -> float:
        """Park this key until the provider's requested cooldown passes.

        Called when the provider returns a rate-limit or transient
        unavailability error — HTTP 429 (e.g. Google's ``RetryInfo.retryDelay``
        or a ``Retry-After`` header) or HTTP 503 ("high demand, try again
        later").  The rate limiter then skips this key (``is_rate_limited``
        returns True) until ``rate_limit_until``, so the scheduler doesn't
        re-slam it.

        Backoff is escalating: each consecutive 429/503 (no intervening
        success) doubles the wait, capped at :data:`MAX_COOLDOWN_SECONDS`.
        When the error carries no explicit delay, the default is long if the
        reason reads like quota exhaustion
        (``QUOTA_EXHAUSTED_COOLDOWN_SECONDS``) and short otherwise
        (``DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS``).

        Returns the cooldown, in seconds.
        """
        hits = (self.rate_limit_hits or 0) + 1
        base = retry_after_seconds
        if not base or base <= 0:
            base = (
                QUOTA_EXHAUSTED_COOLDOWN_SECONDS
                if self._looks_like_quota(reason)
                else DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
            )
        # level is 0-based; 4+ consecutive hits stop growing (8x ceiling).
        level = min(hits - 1, 3)
        cooldown = min(base * (2 ** level), MAX_COOLDOWN_SECONDS)
        now = timezone.now()
        until = now + timedelta(seconds=cooldown)
        self.atomic_update(
            rate_limit_until=until,
            rate_limit_hits=hits,
            status=HealthStatus.RATE_LIMITED,
            status_reason=(reason or "")[:512],
            status_changed_at=now,
            status_retry_at=until,
            consecutive_failures=hits,
        )
        self.rate_limit_until = until
        self.rate_limit_hits = hits
        self.status = HealthStatus.RATE_LIMITED
        self.status_reason = (reason or "")[:512]
        self.status_changed_at = now
        self.status_retry_at = until
        self.consecutive_failures = hits
        return cooldown

    def clear_provider_cooldown(self) -> None:
        """Clear any active provider cooldown (e.g. after a successful call).

        Also resets the consecutive-hit counter and the observed health status
        so the next 429 starts from the base cooldown again.
        """
        if self.rate_limit_until or self.rate_limit_hits or self.status != HealthStatus.HEALTHY:
            self.atomic_update(
                rate_limit_until=None,
                rate_limit_hits=0,
                status=HealthStatus.HEALTHY,
                status_reason="",
                status_detail={},
                status_changed_at=timezone.now(),
                status_retry_at=None,
                consecutive_failures=0,
            )
            self.rate_limit_until = None
            self.rate_limit_hits = 0
            self.status = HealthStatus.HEALTHY
            self.status_reason = ""
            self.status_detail = {}
            self.status_changed_at = timezone.now()
            self.status_retry_at = None
            self.consecutive_failures = 0

    def requests_last_minute(self) -> int:
        """Number of successful responses in the last 60 seconds for this key."""
        since = timezone.now() - timedelta(seconds=60)
        return Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=since
        ).count()

    def requests_last_hour(self) -> int:
        """Number of successful responses in the last 60 minutes for this key."""
        since = timezone.now() - timedelta(minutes=60)
        return Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=since
        ).count()

    def requests_today(self) -> int:
        """Number of successful responses since midnight today for this key."""
        today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=today
        ).count()

    def tokens_last_minute(self) -> int:
        """Total tokens (prompt + completion) in last 60 seconds for this key."""
        since = timezone.now() - timedelta(seconds=60)
        result = Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=since
        ).aggregate(total=Sum("prompt_tokens") + Sum("completion_tokens"))
        return result["total"] or 0

    def tokens_last_hour(self) -> int:
        """Total tokens (prompt + completion) in the last 60 minutes for this key."""
        since = timezone.now() - timedelta(minutes=60)
        result = Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=since
        ).aggregate(total=Sum("prompt_tokens") + Sum("completion_tokens"))
        return result["total"] or 0

    def tokens_today(self) -> int:
        """Total tokens (prompt + completion) since midnight today for this key."""
        today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        result = Response.objects.filter(
            query__apikey=self, status="SUCCESS", created_at__gte=today
        ).aggregate(total=Sum("prompt_tokens") + Sum("completion_tokens"))
        return result["total"] or 0

    def recent_query_error_stats(self, limit: int = 100) -> dict[str, Any]:
        """Error rate over the last *limit* completed queries made with this key."""
        return recent_query_error_stats(Response.objects.filter(query__apikey=self), limit=limit)

    def status_summary(self) -> dict[str, Any]:
        """UI-ready status for this key, including live rate-limit gates."""
        limited, reason = self.is_rate_limited()
        summary = _status_summary(
            self,
            rate_limited=limited,
            rate_limit_reason=reason,
            active_calls=self.active_call_count(),
            parallel_limit=self.api_provider.limit_parallel_calls if self.api_provider_id else 0,
        )
        summary["error_stats"] = self.recent_query_error_stats()
        return summary

    def active_call_count(self) -> int:
        """Number of LLM queries currently ACTIVE using this specific key."""
        from server.models.queries.query import Query

        return Query.objects.filter(apikey=self, status="ACTIVE").count()

    def blocking_reason(self) -> str:
        """Return why this key must not be used, or ``""`` when it is usable.

        Covers the cheap, non-counting gates only (enabled switch, observed
        health, active cooldown).  Callers that also need the usage windows
        call :meth:`is_rate_limited` or the provider's per-key counters.
        """
        if not self.enabled:
            return "disabled"
        if self.status == HealthStatus.AUTH_ERROR and self.health_blocks_calls():
            return "auth_error"
        if self.status == HealthStatus.DEGRADED and self.health_blocks_calls():
            retry_at = self.status_retry_at.isoformat() if self.status_retry_at else ""
            return f"degraded_until:{retry_at}"
        if self.rate_limit_until and timezone.now() < self.rate_limit_until:
            return f"cooldown_until:{self.rate_limit_until.isoformat()}"
        return ""

    def is_rate_limited(self) -> tuple[bool, str]:
        """Check all key-level limits.

        Returns:
            A tuple ``(is_limited, reason)`` where ``reason`` is empty when not limited.
        """
        blocking = self.blocking_reason()
        if blocking:
            return True, blocking

        if self.limit_request_per_minute > 0:
            rpm = self.requests_last_minute()
            if rpm >= self.limit_request_per_minute:
                return True, f"rpm:{rpm}/{self.limit_request_per_minute}"

        if self.limit_request_per_day > 0:
            rpd = self.requests_today()
            if rpd >= self.limit_request_per_day:
                return True, f"rpd:{rpd}/{self.limit_request_per_day}"

        if self.limit_tokens_per_minute > 0:
            tpm = self.tokens_last_minute()
            if tpm >= self.limit_tokens_per_minute:
                return True, f"tpm:{tpm}/{self.limit_tokens_per_minute}"

        if self.limit_tokens_per_day > 0:
            tpd = self.tokens_today()
            if tpd >= self.limit_tokens_per_day:
                return True, f"tpd:{tpd}/{self.limit_tokens_per_day}"

        return False, ""

    def pending_calls(self):
        """All AgentTaskCalls waiting due to this key's rate limits, FIFO order.

        Note: calls waiting on the model limit show up in ``AiModel.pending_calls()``.
        """
        from server.models.tasks.agent_task_call import (AgentTaskCall, pending_rate_limit_call_ids)
        return AgentTaskCall.objects.filter(pk__in=pending_rate_limit_call_ids(provider_id=self.api_provider_id)).order_by("created_at")

    def _looks_like_quota(self, reason: str) -> bool:
        """Best-effort detection of quota exhaustion from a 429 message."""
        message = (reason or "").lower()
        return any(pattern in message for pattern in QUOTA_REASON_PATTERNS)

    def __str__(self) -> str:
        return f"ApiKey:{self.comment or self.pk} ({self.api_provider})"
