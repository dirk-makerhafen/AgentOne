"""Deterministic writer for the split model-card JSON dataset.

Layout: one common card per canonical model under ``models/<slug>.json`` and a
thin provider offering under ``providers/<provider>/<model>.json`` (plus the
provider identity file ``providers/<provider>/<provider>.json``).  Common facts
live on the card; provider-specific availability, pricing and overrides stay on
the offering.  Writes are atomic and byte-stable (sorted keys, UTF-8, trailing
newline).

Pruning is marker-based: only files carrying our ``_generated_by`` marker are
ever removed, so hand-written JSON and the markdown research cards are left
alone.  Stale provider offering files and orphaned common cards are removed;
provider directories are removed once empty.  Free candidates are split into one
file per provider plus a small index in the free-tier cache, so an LLM can read
them incrementally.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from registry.catalog.model_cards import (
    build_common_cards,
    common_card_path,
    offering_record,
)
from registry.catalog.normalize import FREE_MODEL_SOURCE, GENERATED_BY, slugify
from registry.catalog.sources import read_json



def _files_semantically_equal(path: Path, record: dict[str, Any]) -> bool:
    """Compare existing file content with *record* by parsing both as JSON.

    This avoids spurious diffs when the only difference is key order
    (e.g. old files written without ``sort_keys=True``).
    """
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return current == record


def write_json(path: Path, data: Any) -> None:
    """Write one canonical JSON file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


FREE_INDEX_FILE = "index.json"
CATALOG_UPDATED_AT = "catalog_updated_at"
# OpenAI-style ``/v1/models`` endpoints echo the time of the request in
# ``created``.  Several upstream feeds (notably OpenCode Zen/Go) do that, so a
# fresh fetch changes the value even though the model did not.  Keep the first
# value written for a record instead of treating it as a content change.
VOLATILE_FIELDS = frozenset({"created"})


def split_dataset_paths(
    providers: dict[str, dict],
    models: dict[tuple[str, str], dict],
    root: Path,
) -> tuple[dict[Path, dict[str, Any]], dict[Path, dict[str, Any]]]:
    """Map output paths to provider offerings and common model cards.

    Returns ``(provider_paths, common_paths)``.  Provider paths contain the
    provider identity file and one slim offering per provider-local model;
    common paths contain one card per canonical model slug.
    """
    root = Path(root)
    common_cards = build_common_cards(models)
    provider_expected: dict[Path, dict[str, Any]] = {}

    for slug, record in providers.items():
        provider_expected[root / "providers" / slug / f"{slug}.json"] = record
    for (provider_slug, model_slug), record in models.items():
        path = root / "providers" / provider_slug / f"{model_slug}.json"
        if path in provider_expected:
            # A model slug can equal its provider slug (e.g. morph/morph).
            # Keep both records instead of letting the model overwrite the
            # provider file the loader reads first.
            path = path.with_name(f"{model_slug}.model.json")
            if path in provider_expected:
                raise ValueError(f"Catalog filename collision: {path}")
        provider_expected[path] = offering_record(
            provider_slug,
            model_slug,
            record,
            common_cards[model_slug],
        )

    common_expected = {
        common_card_path(root, slug): card for slug, card in sorted(common_cards.items())
    }
    return provider_expected, common_expected


def dataset_paths(
    providers: dict[str, dict],
    models: dict[tuple[str, str], dict],
    root: Path,
) -> dict[Path, dict[str, Any]]:
    """Backward-compatible provider-path view of :func:`split_dataset_paths`."""
    return split_dataset_paths(providers, models, root)[0]


CURATED_PROVIDER_FIELDS = (
    "description",
    "setup_instructions",
    "url",
    "api_key_url",
    "default_api_key",
    "doc",
    "litellm_prefix",
    "wire",
    "research_sources",
)
CURATED_RANK_FIELDS = (
    "leaderboard_id",
    "leaderboard_rank",
    "leaderboard_rank_estimated",
)


def _is_generated(path: Path) -> bool:
    payload = read_json(path, {})
    return isinstance(payload, dict) and payload.get("_generated_by") == GENERATED_BY


def _is_free_generated(path: Path) -> bool:
    payload = read_json(path, {})
    return isinstance(payload, dict) and payload.get("generated_from") == FREE_MODEL_SOURCE


def _with_preserved_evidence(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Keep free-candidate evidence attached to an existing model file."""
    existing = read_json(path, {})
    if isinstance(existing, dict) and isinstance(existing.get("candidate_evidence"), dict):
        return {**record, "candidate_evidence": existing["candidate_evidence"]}
    return record


def _with_preserved_provider_fields(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Keep agent-curated provider prose from being lost on regeneration."""
    if path.parent.name != path.stem:
        return record
    existing = read_json(path, {})
    if not isinstance(existing, dict):
        return record
    curated = {
        key: existing[key]
        for key in CURATED_PROVIDER_FIELDS
        if existing.get(key) not in (None, "", [], {})
    }
    return {**record, **curated} if curated else record


def _with_preserved_common_fields(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Keep curated rank overlays on generated common model cards."""
    existing = read_json(path, {})
    if not isinstance(existing, dict):
        return record
    curated = {
        key: existing[key]
        for key in CURATED_RANK_FIELDS
        if existing.get(key) not in (None, "", [], {})
    }
    return {**record, **curated} if curated else record


def generation_timestamp() -> str:
    """UTC ISO-8601 stamp used for records whose content changed."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _without_timestamp(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != CATALOG_UPDATED_AT}


def _with_update_timestamp(
    path: Path,
    record: dict[str, Any],
    updated_at: str,
) -> dict[str, Any]:
    """Stamp a record when its content changes; keep the old stamp otherwise."""
    existing = read_json(path, {})
    if isinstance(existing, dict) and _without_timestamp(existing) == _without_timestamp(record):
        previous = existing.get(CATALOG_UPDATED_AT)
        if previous:
            return {**record, CATALOG_UPDATED_AT: previous}
    return {**record, CATALOG_UPDATED_AT: updated_at}


def _without_volatile(value: Any) -> Any:
    """Deep copy of *value* with volatile fields removed."""
    if isinstance(value, dict):
        return {
            key: _without_volatile(item)
            for key, item in value.items()
            if key not in VOLATILE_FIELDS
        }
    if isinstance(value, list):
        return [_without_volatile(item) for item in value]
    return value


def _stable_key(value: Any) -> str | None:
    """Identity for matching list items while ignoring volatile fields."""
    if not isinstance(value, dict):
        return None
    try:
        return json.dumps(
            _without_volatile(value), sort_keys=True, ensure_ascii=False, default=str
        )
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return None


def _preserve_volatile(existing: Any, record: Any) -> Any:
    """Copy volatile values from the matching existing item into *record*."""
    if isinstance(record, dict):
        result = {
            key: _preserve_volatile(existing.get(key) if isinstance(existing, dict) else None, value)
            for key, value in record.items()
        }
        if isinstance(existing, dict):
            for field in VOLATILE_FIELDS & existing.keys():
                if field in result:
                    result[field] = existing[field]
        return result
    if isinstance(record, list) and isinstance(existing, list):
        by_key: dict[str, Any] = {}
        for item in existing:
            key = _stable_key(item)
            if key is not None:
                by_key.setdefault(key, item)
        result = []
        for index, item in enumerate(record):
            key = _stable_key(item)
            match = by_key.get(key)
            if match is None and key is None and index < len(existing):
                match = existing[index]
            result.append(_preserve_volatile(match, item))
        return result
    return record


def _with_preserved_volatile_fields(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Keep volatile upstream values (e.g. fetch-time ``created``) stable."""
    existing = read_json(path, {})
    if not isinstance(existing, dict):
        return record
    return _preserve_volatile(existing, record)


def _remove_empty_dirs(base: Path, *, remove_base: bool = False) -> None:
    if not base.is_dir():
        return
    for child in sorted(base.iterdir(), reverse=True):
        if child.is_dir() and not any(child.iterdir()):
            child.rmdir()
    if remove_base and not any(base.iterdir()):
        base.rmdir()


def _sync_record(path: Path, record: dict[str, Any], dry_run: bool) -> bool:
    """Write one record; return True when written, False when already current."""
    if path.exists():
        if _files_semantically_equal(path, record):
            return False
        if not _is_generated(path):
            raise ValueError(f"Refusing to overwrite non-generated file: {path}")
    if not dry_run:
        write_json(path, record)
    return True


def _write_provider_records(
    expected: dict[Path, dict[str, Any]],
    *,
    dry_run: bool,
    stamp: str,
) -> tuple[int, int]:
    written = 0
    unchanged = 0
    for path, record in sorted(expected.items(), key=lambda item: str(item[0])):
        record = _with_preserved_evidence(path, record)
        record = _with_preserved_provider_fields(path, record)
        record = _with_preserved_volatile_fields(path, record)
        record = _with_update_timestamp(path, record, stamp)
        if _sync_record(path, record, dry_run):
            written += 1
        else:
            unchanged += 1
    return written, unchanged


def _write_common_records(
    expected: dict[Path, dict[str, Any]],
    *,
    dry_run: bool,
    stamp: str,
    free_only: bool,
) -> tuple[int, int]:
    written = 0
    unchanged = 0
    for path, record in sorted(expected.items(), key=lambda item: str(item[0])):
        if free_only and path.exists() and _is_generated(path) and not _is_free_generated(path):
            # A common card already owned by the main catalog is authoritative;
            # the free pass must not overwrite it with a thinner subset.
            unchanged += 1
            continue
        record = _with_preserved_common_fields(path, record)
        record = _with_update_timestamp(path, record, stamp)
        if _sync_record(path, record, dry_run):
            written += 1
        else:
            unchanged += 1
    return written, unchanged


def _seed_common_rank_fields(
    root: Path,
    models: dict[tuple[str, str], dict],
) -> None:
    """Move curated rank overlays from legacy provider files onto new cards.

    Before the common-card split, ranks lived on every provider-local model
    file.  On the first generation of a card, copy those overlays into the
    in-memory record so the curated rank is not lost.
    """
    for (provider_slug, model_slug), record in models.items():
        if common_card_path(root, model_slug).exists():
            continue
        path = root / "providers" / provider_slug / f"{model_slug}.json"
        if model_slug == provider_slug:
            path = path.with_name(f"{model_slug}.model.json")
        existing = read_json(path, {})
        if not isinstance(existing, dict):
            continue
        for key in CURATED_RANK_FIELDS:
            if record.get(key) in (None, "", [], {}) and existing.get(key) not in (
                None,
                "",
                [],
                {},
            ):
                record[key] = existing[key]


def sync_dataset(  # pylint: disable=too-many-arguments
    providers: dict[str, dict],
    models: dict[tuple[str, str], dict],
    root: Path,
    *,
    dry_run: bool = False,
    prune: bool = True,
    updated_at: str | None = None,
) -> dict[str, Any]:
    # pylint: disable=too-many-locals,too-many-branches
    """Write the dataset and remove generated files no longer in the sources.

    Writes slim provider offering records plus one common card per canonical
    model slug.  Returns a summary with written/removed counts and example
    paths.  When ``dry_run`` is true nothing is written or deleted; the summary
    describes what would change.
    """
    root = Path(root)
    _seed_common_rank_fields(root, models)
    provider_expected, common_expected = split_dataset_paths(providers, models, root)
    stamp = updated_at or generation_timestamp()
    written, unchanged = _write_provider_records(
        provider_expected, dry_run=dry_run, stamp=stamp
    )
    common_written, common_unchanged = _write_common_records(
        common_expected, dry_run=dry_run, stamp=stamp, free_only=False
    )
    written += common_written
    unchanged += common_unchanged
    removed: list[str] = []
    expected = {**provider_expected, **common_expected}

    if prune:
        for base in (root / "providers", root / "models"):
            if not base.is_dir():
                continue
            paths = base.glob("*.json") if base.name == "models" else base.rglob("*.json")
            for path in sorted(paths):
                if path.name.endswith(".tmp") or path in expected or not _is_generated(path):
                    continue
                if _is_free_generated(path):
                    continue
                if not dry_run:
                    path.unlink()
                removed.append(path.relative_to(root).as_posix())

        if not dry_run:
            _remove_empty_dirs(root / "providers")
            _remove_empty_dirs(root / "models")

    return {
        "written": written,
        "unchanged": unchanged,
        "removed": len(removed),
        "removed_examples": removed[:20],
        "total_files": len(expected),
        "dry_run": dry_run,
    }


def sync_free_models(
    providers: dict[str, dict],
    models: dict[tuple[str, str], dict],
    root: Path,
    *,
    dry_run: bool = False,
    updated_at: str | None = None,
) -> dict[str, Any]:
    # pylint: disable=too-many-locals
    """Write free-backed offering records and common cards; prune our own files."""
    root = Path(root)
    _seed_common_rank_fields(root, models)
    provider_expected, common_expected = split_dataset_paths(providers, models, root)
    stamp = updated_at or generation_timestamp()
    written, unchanged = _write_provider_records(
        provider_expected, dry_run=dry_run, stamp=stamp
    )
    common_written, common_unchanged = _write_common_records(
        common_expected, dry_run=dry_run, stamp=stamp, free_only=True
    )
    written += common_written
    unchanged += common_unchanged
    removed: list[str] = []

    base = root / "providers"
    if base.is_dir():
        for path in sorted(base.rglob("*.json")):
            if path in provider_expected or not _is_free_generated(path):
                continue
            if not dry_run:
                path.unlink()
            removed.append(path.relative_to(root).as_posix())
        if not dry_run:
            _remove_empty_dirs(base)

    common_base = root / "models"
    if common_base.is_dir():
        for path in sorted(common_base.glob("*.json")):
            if path in common_expected or not _is_free_generated(path):
                continue
            if not dry_run:
                path.unlink()
            removed.append(path.relative_to(root).as_posix())
        if not dry_run:
            _remove_empty_dirs(common_base)

    return {
        "written": written,
        "unchanged": unchanged,
        "removed": len(removed),
        "removed_examples": removed[:20],
        "total_files": len(provider_expected) + len(common_expected),
        "dry_run": dry_run,
    }


def _free_paths(candidates: dict[str, Any], output_dir: Path) -> dict[Path, dict[str, Any]]:
    """Map output paths to provider-local free-candidate documents."""
    base = Path(output_dir)
    schema_version = candidates.get("schema_version", 1)
    sources = candidates.get("sources") or []

    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in candidates.get("candidates") or []:
        grouped.setdefault(str(record.get("provider") or "unknown"), []).append(record)

    filenames: dict[str, str] = {}
    expected: dict[Path, dict[str, Any]] = {}
    for provider in sorted(grouped):
        filename = slugify(provider) + ".json"
        if filename in filenames:
            raise ValueError(f"Free-candidate filename collision: {provider}")
        filenames[provider] = filename
        summary = (candidates.get("providers") or {}).get(provider) or {}
        # The envelope already carries the generation marker and provider.
        # Keep only candidate-specific fields; drop legacy names/evidence that
        # used to be repeated on every entry.
        records = [
            {
                key: value
                for key, value in item.items()
                if key not in ("_generated_by", "provider", "slug", "model_file", "signals", "source_names")
            }
            for item in sorted(grouped[provider], key=lambda item: str(item.get("model") or ""))
        ]
        expected[base / filename] = {
            "_generated_by": GENERATED_BY,
            "schema_version": schema_version,
            "sources": sources,
            "provider": provider,
            "name": summary.get("name") or provider,
            "signals": sorted(summary.get("signals") or []),
            "candidate_count": len(records),
            "candidates": records,
        }

    index = {
        "_generated_by": GENERATED_BY,
        "schema_version": schema_version,
        "sources": sources,
        "counts": candidates.get("counts") or {},
        "providers": [
            {
                "provider": provider,
                "file": filenames[provider],
                "name": ((candidates.get("providers") or {}).get(provider) or {}).get("name") or provider,
                "candidate_count": len(grouped[provider]),
            }
            for provider in sorted(grouped)
        ],
    }
    expected[base / FREE_INDEX_FILE] = index
    return expected


def sync_free_candidates(
    candidates: dict[str, Any],
    output_dir: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write provider-local free candidates and prune stale generated files.

    A pre-existing manual file is never overwritten; generated output is
    replaced atomically and is byte-stable like the main dataset. ``output_dir``
    is the free-tier cache's candidates directory, not the versioned root.
    """
    output_dir = Path(output_dir)
    expected = _free_paths(candidates, output_dir)
    written = 0
    unchanged = 0
    removed: list[str] = []

    for path, record in sorted(expected.items(), key=lambda item: str(item[0])):
        if path.exists():
            if _files_semantically_equal(path, record):
                unchanged += 1
                continue
            if not _is_generated(path):
                raise ValueError(f"Refusing to overwrite non-generated file: {path}")
        if not dry_run:
            write_json(path, record)
        written += 1

    if output_dir.is_dir():
        for path in sorted(output_dir.glob("*.json")):
            if path in expected or not _is_generated(path):
                continue
            if not dry_run:
                path.unlink()
            removed.append(path.name)

    return {
        "written": written,
        "unchanged": unchanged,
        "removed": len(removed),
        "removed_examples": removed[:20],
        "total_files": len(expected),
        "directory": output_dir.as_posix(),
        "dry_run": dry_run,
    }
