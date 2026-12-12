"""Split generated model records into common cards and provider offerings.

A model that 42 providers serve is still one model.  The generated dataset keeps
one common card per canonical slug under ``.agentone/models/<slug>.json`` and a
thin provider-local *offering* record under
``.agentone/providers/<provider>/<model>.json``.  Common facts (name, family,
capabilities, context baseline, dates, ranks, aliases) live on the card;
provider-specific availability (provider-side IDs, pricing, limits, free
conditions, wire quirks) stays on the offering.

The split is deterministic: common fields come from the record whose provenance
has the best :data:`SOURCE_PRIORITY`, tie-broken by provider slug.  A provider
that genuinely differs (a smaller context cap, a local display name) keeps an
explicit override on its offering.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from registry.catalog.normalize import (
    FREE_MODEL_SOURCE,
    GENERATED_BY,
    SOURCE_PRIORITY,
)

# Facts that belong to the model itself.  ``name``, ``context_window`` and
# ``max_output_tokens`` are common defaults that an offering may override.
COMMON_MODEL_FIELDS: tuple[str, ...] = (
    "name",
    "developer",
    "family",
    "description",
    "canonical_id",
    "release_date",
    "last_updated",
    "knowledge_cutoff",
    "context_window",
    "max_output_tokens",
    "tool_call",
    "attachment",
    "modalities",
    "reasoning",
    "reasoning_options",
    "interleaved",
    "structured_output",
    "temperature",
    "open_weights",
    "leaderboard_id",
    "leaderboard_rank",
    "leaderboard_rank_estimated",
    "catalog_intelligence_rank",
    "catalog_speed_rank",
    "catalog_size_label",
    "status",
    "experimental",
)

# Common fields a provider record may legitimately override.
OFFERING_OVERRIDE_FIELDS = frozenset({"name", "context_window", "max_output_tokens"})


def _source_rank(record: Mapping[str, Any]) -> int:
    """Best ``SOURCE_PRIORITY`` index among a record's provenance entries."""
    ranks = [
        SOURCE_PRIORITY.index(str(ref.get("source")))
        for ref in record.get("sources") or []
        if isinstance(ref, dict) and str(ref.get("source")) in SOURCE_PRIORITY
    ]
    return min(ranks) if ranks else len(SOURCE_PRIORITY)


def _best_rank(records: list[dict[str, Any]]) -> tuple[int | None, bool]:
    """Return ``(rank, is_estimate)`` using the lowest exact rank, else an estimate."""
    exact = [
        int(record["leaderboard_rank"])
        for record in records
        if isinstance(record.get("leaderboard_rank"), int)
        and not isinstance(record.get("leaderboard_rank"), bool)
        and record["leaderboard_rank"] > 0
    ]
    if exact:
        return min(exact), False
    for record in records:
        estimate = record.get("leaderboard_rank_estimated")
        if estimate not in (None, ""):
            return None, True
    return None, False


def _union_values(records: list[dict[str, Any]], field: str) -> list[str]:
    values = {
        str(value)
        for record in records
        for value in (record.get(field) or [])
        if value not in (None, "")
    }
    return sorted(values)


def build_common_cards(models: Mapping[tuple[str, str], dict[str, Any]]) -> dict[str, dict[str, Any]]:
    # pylint: disable=too-many-locals,too-many-branches
    """Build one common model card per canonical model slug."""
    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for (provider_slug, model_slug), record in models.items():
        grouped.setdefault(str(model_slug), []).append((str(provider_slug), record))

    cards: dict[str, dict[str, Any]] = {}
    for slug, entries in sorted(grouped.items()):
        ordered = sorted(
            entries,
            key=lambda item: (_source_rank(item[1]), item[0], str(item[1].get("name") or "")),
        )
        records = [record for _, record in ordered]
        card: dict[str, Any] = {"_generated_by": GENERATED_BY, "slug": slug}

        for field in COMMON_MODEL_FIELDS:
            if field in ("leaderboard_rank", "leaderboard_rank_estimated"):
                continue
            for record in records:
                value = record.get(field)
                if value not in (None, "", [], {}):
                    card[field] = value
                    break

        rank, estimate = _best_rank(records)
        if rank is not None:
            card["leaderboard_rank"] = rank
        elif estimate:
            for record in records:
                value = record.get("leaderboard_rank_estimated")
                if value not in (None, ""):
                    card["leaderboard_rank_estimated"] = value
                    break

        aliases = _union_values(records, "aliases")
        if slug not in aliases:
            aliases.append(slug)
        if aliases:
            card["aliases"] = sorted(set(aliases))
        variants = _union_values(records, "variants")
        if variants:
            card["variants"] = variants
        source_names = sorted(
            {
                str(ref.get("source"))
                for record in records
                for ref in record.get("sources") or []
                if isinstance(ref, dict) and ref.get("source")
            }
        )
        if source_names:
            # Full per-provider provenance lives on each offering; the card
            # only needs to say which upstream feeds contributed.
            card["source_names"] = source_names

        markers = {record.get("generated_from") for record in records if record.get("generated_from")}
        if markers == {FREE_MODEL_SOURCE}:
            card["generated_from"] = FREE_MODEL_SOURCE

        cards[slug] = card
    return cards


def offering_record(
    provider_slug: str,
    model_slug: str,
    record: Mapping[str, Any],
    common: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the slim provider-local offering for one model record."""
    offering: dict[str, Any] = {
        "_generated_by": GENERATED_BY,
        "provider": provider_slug,
        "model": model_slug,
    }
    for field, value in record.items():
        if field in ("_generated_by", "provider", "model", "slug"):
            continue
        if field in ("aliases", "variants"):
            continue
        if field in COMMON_MODEL_FIELDS and field not in OFFERING_OVERRIDE_FIELDS:
            continue
        if value in (None, "", [], {}):
            continue
        if field == "name" and value == common.get("name"):
            continue
        if field in ("context_window", "max_output_tokens") and str(value) == str(
            common.get(field)
        ):
            continue
        offering[field] = value
    return offering


def common_card_path(root: Path, slug: str) -> Path:
    """Return the output path for a common model card."""
    return Path(root) / "models" / f"{slug}.json"
