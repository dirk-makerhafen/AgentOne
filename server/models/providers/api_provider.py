"""API Provider model — top-level provider with parallel-call limits."""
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
from server.models.queries.query import Query
from server.models.queries.response import Response
from server.models.providers.usage_windows import (
    EMPTY_WINDOW_STATS,
    grouped_window_stats,
    window_stats,
)
from runtime.observable_keys import root_key, row_key


class ApiProvider(HealthTrackedModel, BaseModel):
    """An API provider (e.g. OpenAI, Ollama) hosting one or more AI models.

    ``enabled`` is the manifest/admin intent; the inherited ``status*`` fields
    record observed health (auth failures, repeated 5xx, ...).
    """

    OBSERVABLE_EXCLUDED_FIELDS = frozenset({"default_api_key"})


    name = models.CharField(max_length=512)
    url = models.CharField(max_length=512, default="")

    # Human-facing provider metadata sourced from ``providers/<slug>.md``.
    description = models.TextField(max_length=65000, default="", blank=True)
    setup_instructions = models.TextField(max_length=65000, default="", blank=True)
    api_key_url = models.CharField(max_length=512, default="", blank=True)

    # Free-tier policy sourced from ``providers/<slug>.free_models.md``.  Kept
    # separate from the identity/setup fields above so the pure provider card
    # stays free of free-tier assumptions.
    free_setup_instructions = models.TextField(max_length=65000, default="", blank=True)
    free_verified = models.CharField(max_length=32, default="", blank=True)

    # Optional keyless access (e.g. ``default_api_key: public``).  Providers
    # that carry this can be used without an ``ApiKey`` row.
    default_api_key = models.CharField(max_length=512, default="", blank=True)

    # Stable identity for file-based loading: the ``providers/<slug>.md``
    # filename stem.  Upserts match on slug so a frontmatter ``name:`` rename
    # updates the row instead of creating a duplicate.  Auto-filled from
    # ``name`` on save when empty, so UI/test creations keep working.
    slug = models.CharField(max_length=128, unique=True)

    # Set to False by the provider loader when no manifest file supplies this
    # provider anymore (instead of deleting the row, so history stays intact).
    enabled = models.BooleanField(default=True)

    # LiteLLM provider prefix used when routing to this provider, e.g. ``groq``,
    # ``gemini`` or ``openrouter``.  Empty means the provider is OpenAI-compatible
    # and is routed through ``openai/`` with ``url`` as the api_base.
    litellm_prefix = models.CharField(max_length=64, default="", blank=True)

    # Whether the provider runs on a local machine (e.g. Ollama on localhost).
    # Local providers can still serve cloud models — those are distinguished
    # per-model via ``AiModel.is_cloud`` and are filtered out of the
    # "Local providers" settings section.
    is_local = models.BooleanField(default=False)

    # Created through the UI rather than the generated catalog.  The catalog
    # loader leaves these providers (and their offerings) alone so manually
    # added endpoints and models survive a reload.
    is_custom = models.BooleanField(default=False)

    # Maximum simultaneous active runs across ALL models for this provider.
    # Useful for local providers (e.g. Ollama) where concurrency is hardware-bound.
    # 0 = unlimited.
    limit_parallel_calls = models.IntegerField(default=0)

    # Timestamp of the last successful LLM call through this provider.
    last_usage = models.DateTimeField(null=True, blank=True)

    limit_request_per_minute = models.IntegerField(default=0)
    limit_request_per_hour = models.IntegerField(default=0)
    limit_request_per_day = models.IntegerField(default=0)
    limit_request_per_week = models.IntegerField(default=0)
    limit_request_per_month = models.IntegerField(default=0)

    limit_tokens_per_minute = models.IntegerField(default=0)
    limit_tokens_per_hour = models.IntegerField(default=0)
    limit_tokens_per_day = models.IntegerField(default=0)
    limit_tokens_per_week = models.IntegerField(default=0)
    limit_tokens_per_month = models.IntegerField(default=0)

    def observable_keys(self, previous=None):
        return [row_key(self, self.pk), root_key(self)]
    @property
    def total_llm_queries(self) -> int:
        """Total number of queries made through this provider."""
        return Query.objects.filter(
            related_response__aimodel__api_provider=self
        ).distinct().count()

    @property
    def total_prompt_tokens(self) -> int:
        """Total prompt tokens consumed across all responses for this provider."""
        result = Response.objects.filter(
            aimodel__api_provider=self
        ).aggregate(total=Sum("prompt_tokens"))["total"]
        return result or 0

    @property
    def total_completion_tokens(self) -> int:
        """Total completion tokens consumed across all responses for this provider."""
        result = Response.objects.filter(
            aimodel__api_provider=self
        ).aggregate(total=Sum("completion_tokens"))["total"]
        return result or 0

    def active_call_count(self, exclude_taskrun_id: int | None = None) -> int:
        """Total active runs across all models for this provider.

        ``exclude_taskrun_id`` optionally skips a run — the admission check
        inside ``RateLimitChecker`` runs from an already-``ACTIVE`` task run
        (``RunScheduler._apply_async`` transitions the run before the task
        body executes), so without this the checker counts *itself* against
        the parallel cap and a single call at ``limit_parallel_calls=1``
        deadlocks.
        """
        from server.models.tasks.agent_task_run import AgentTaskRun

        return AgentTaskRun.census_active_count(
            api_provider=self, exclude_taskrun_id=exclude_taskrun_id
        )

    def _responses_since(self, since, apikey=None) -> int:
        """Successful responses since *since*, optionally scoped to one key.

        When ``apikey`` is given only responses made through that key count —
        provider free-tier windows are per key, exactly like
        ``limit_parallel_calls``.
        """
        qs = Response.objects.filter(
            aimodel__api_provider=self,
            status="SUCCESS",
            created_at__gte=since,
        )
        if apikey is not None:
            qs = qs.filter(query__apikey=apikey)
        return qs.count()

    def requests_last_minute(self, apikey=None) -> int:
        """Number of successful responses in the last 60 seconds."""
        since = timezone.now() - timedelta(seconds=60)
        return self._responses_since(since, apikey=apikey)

    def requests_last_hour(self, apikey=None) -> int:
        """Number of successful responses in the last 60 minutes."""
        since = timezone.now() - timedelta(minutes=60)
        return self._responses_since(since, apikey=apikey)

    def requests_today(self, apikey=None) -> int:
        """Number of successful responses since midnight today."""
        today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return self._responses_since(today, apikey=apikey)

    def tokens_since(self, since, apikey=None) -> int:
        """Total tokens (prompt + completion) in successful responses since a datetime."""
        qs = Response.objects.filter(
            aimodel__api_provider=self,
            status="SUCCESS",
            created_at__gte=since,
        )
        if apikey is not None:
            qs = qs.filter(query__apikey=apikey)
        result = qs.aggregate(total=Sum("prompt_tokens") + Sum("completion_tokens"))
        return result["total"] or 0

    def tokens_last_minute(self, apikey=None) -> int:
        since = timezone.now() - timedelta(seconds=60)
        return self.tokens_since(since, apikey=apikey)

    def tokens_last_hour(self, apikey=None) -> int:
        since = timezone.now() - timedelta(minutes=60)
        return self.tokens_since(since, apikey=apikey)

    def tokens_today(self, apikey=None) -> int:
        today = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return self.tokens_since(today, apikey=apikey)

    def recent_query_error_stats(self, limit: int = 100, apikey=None) -> dict[str, Any]:
        """Error rate over the last *limit* completed queries for this provider.

        ``apikey`` narrows the sample to one key.  The definition of "error"
        lives in :func:`server.models.providers.status.recent_query_error_stats`
        so provider and key cards agree.
        """
        responses = Response.objects.filter(aimodel__api_provider=self)
        if apikey is not None:
            responses = responses.filter(query__apikey=apikey)
        return recent_query_error_stats(responses, limit=limit)

    def status_summary(self) -> dict[str, Any]:
        """UI-ready status for the provider plus each of its enabled keys."""
        limited, reason = self.is_rate_limited()
        summary = _status_summary(
            self,
            rate_limited=limited,
            rate_limit_reason=reason,
            active_calls=self.active_call_count(),
            parallel_limit=self.limit_parallel_calls,
        )
        summary["keys"] = [key.status_summary() for key in self.api_keys.filter(enabled=True)]
        summary["error_stats"] = self.recent_query_error_stats()
        return summary

    @property
    def usable(self) -> bool:
        """Whether this provider can make LLM calls — has enabled keys or a default key."""
        return (
            self.api_keys.filter(enabled=True).exists()
            or bool(self.default_api_key)
        )

    def all_enabled_keys_auth_failed(self) -> bool:
        """True when every enabled key (or the keyless default) is auth-blocked.

        Used to decide whether a 401/403 belongs on the provider rather than a
        single key.  A keyless provider (``default_api_key``) has no key rows,
        so any auth failure there is provider-wide.
        """
        keys = list(self.api_keys.filter(enabled=True))
        if not keys:
            return True
        return all(key.status == HealthStatus.AUTH_ERROR for key in keys)

    def _check_windows(self, stats: dict[str, int]) -> tuple[bool, str]:
        """Evaluate the six request/token windows from one aggregate row.

        Check order and reason strings are identical to the historical
        per-window helpers — only the query count changed (one conditional
        aggregate instead of up to six COUNT/SUMs).  The parallel cap is
        deliberately not handled here; it needs the live ACTIVE census.
        """
        windows = (
            ("limit_request_per_minute", stats["rpm"], "rpm"),
            ("limit_request_per_hour", stats["rph"], "rph"),
            ("limit_request_per_day", stats["rpd"], "rpd"),
            ("limit_tokens_per_minute", stats["tpm"], "tpm"),
            ("limit_tokens_per_hour", stats["tph"], "tph"),
            ("limit_tokens_per_day", stats["tpd"], "tpd"),
        )
        for field, value, label in windows:
            limit = getattr(self, field)
            if limit > 0 and value >= limit:
                return True, f"{label}:{value}/{limit}"
        return False, ""

    def _key_is_rate_limited(self, key) -> tuple[bool, str]:
        """Provider free-tier caps scoped to ONE key.

        Provider limits are PER API KEY — a provider with N enabled keys can
        drive N× the concurrency (each key gets its own parallel-slot, request
        and token windows).  The parallel census is live ACTIVE queries stamped
        with that key (``call_llm`` sets ``Query.apikey`` when a call enters
        ACTIVE), which is the same census ``ApiKey.active_call_count`` exposes.
        """
        if self.limit_parallel_calls > 0:
            active = Query.objects.filter(apikey=key, status="ACTIVE").count()
            if active >= self.limit_parallel_calls:
                return True, f"parallel_calls:{active}/{self.limit_parallel_calls}"

        stats = window_stats(
            Response.objects.filter(aimodel__api_provider=self, query__apikey=key)
        )
        return self._check_windows(stats)

    def _provider_wide_is_rate_limited(self, exclude_taskrun_id: int | None) -> tuple[bool, str]:
        """Provider-wide counting used only for keyless configs.

        When the provider resolves requests through ``default_api_key`` (no
        ``ApiKey`` rows exist) there is no per-key dimension, so the caps
        aggregate across the whole provider via the active-run census.

        A provider-wide ``AUTH_ERROR`` is only honoured when there are no keys
        (keyless ``default_api_key``); with key rows the per-key status is the
        source of truth, so adding a fresh key immediately makes the provider
        usable again without waiting for a manual clear.
        """
        if self.limit_parallel_calls > 0:
            active = self.active_call_count(exclude_taskrun_id=exclude_taskrun_id)
            if active >= self.limit_parallel_calls:
                return True, f"parallel_calls:{active}/{self.limit_parallel_calls}"

        stats = window_stats(Response.objects.filter(aimodel__api_provider=self))
        return self._check_windows(stats)

    def is_rate_limited(self, apikey=None, exclude_taskrun_id: int | None = None) -> tuple[bool, str]:
        """Check provider rate caps, which apply PER API KEY.

        With a keyed provider the parallel-slot + request/token windows are
        counted per key (see :meth:`_key_is_rate_limited`).  This method
        aggregates: it reports the provider "rate limited" only when EVERY
        enabled key is individually unavailable (disabled, health-blocked,
        cooling down) or at its own cap, which is what the composer picker and
        provider views need — a splintered key must never block its siblings.

        ``apikey=None`` with no ``ApiKey`` rows (keyless config via
        ``default_api_key``) falls back to provider-wide counting.  When a
        specific key is passed, its individual cap is returned.

        ``exclude_taskrun_id`` forwards to :meth:`active_call_count` for the
        keyless provider-wide parallel census so the run performing the
        admission check is not counted against itself.

        Returns:
            A tuple ``(is_limited, reason)`` where ``reason`` is empty when not limited.
        """
        if apikey is not None:
            return self._key_is_rate_limited(apikey)

        keys = list(self.api_keys.filter(enabled=True))
        if keys:
            # Batch both per-key censuses — windows and ACTIVE queries — into
            # one grouped query each, instead of ~7 queries per key.
            stats_by_key = grouped_window_stats(
                Response.objects.filter(
                    aimodel__api_provider=self, query__apikey__in=keys
                ),
                "query__apikey_id",
            )
            active_by_key = dict(
                Query.objects.filter(apikey__in=keys, status="ACTIVE")
                .values_list("apikey_id")
                .annotate(n=models.Count("pk"))
                .values_list("apikey_id", "n")
            )
            reasons = []
            for key in keys:
                # Cheap non-counting gate first (disabled/health/cooldown),
                # then the provider's per-key usage windows.
                reason = key.blocking_reason()
                if not reason:
                    if self.limit_parallel_calls > 0:
                        active = active_by_key.get(key.pk, 0)
                        if active >= self.limit_parallel_calls:
                            reason = f"parallel_calls:{active}/{self.limit_parallel_calls}"
                    if not reason:
                        limited, reason = self._check_windows(
                            stats_by_key.get(key.pk, EMPTY_WINDOW_STATS)
                        )
                        if not limited:
                            return False, ""
                reasons.append(reason)
            return True, ";".join(reasons) or "all_keys_capped"

        if self.status == HealthStatus.AUTH_ERROR:
            return True, "auth_error"

        return self._provider_wide_is_rate_limited(exclude_taskrun_id)

    def pending_calls(self):
        """All rate-limited calls for any model on this provider, FIFO order."""
        from server.models.tasks.agent_task_call import (AgentTaskCall, pending_rate_limit_call_ids)
        return AgentTaskCall.objects.filter(pk__in=pending_rate_limit_call_ids(provider_id=self.pk)).order_by("created_at")

    def save(self, *args, **kwargs) -> Any:
        if not self.slug:
            import re

            base = re.sub(r"[^a-z0-9]+", "-", (self.name or "").lower()).strip("-") or "provider"
            slug, n = base, 2
            while (
                ApiProvider.objects.filter(slug=slug)
                .exclude(pk=self.pk)
                .exists()
            ):
                slug, n = f"{base}-{n}", n + 1
            self.slug = slug
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return "ApiProvider:" + self.name
