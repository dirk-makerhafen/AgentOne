"""Rebuild the canonical provider/model JSON dataset from upstream sources."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from registry.catalog.build import build_dataset
from registry.catalog.credentials import resolve_credentials
from registry.catalog.dates import DEFAULT_AGE_CUTOFF_MONTHS, DEFAULT_KNOWLEDGE_CUTOFF_MONTHS
from registry.catalog.sources import (
    cache_dir,
    fetch_provider_model_lists,
    fetch_sources,
)
from registry.catalog.write import generation_timestamp, sync_dataset
from runtime.paths import agentone_root


class Command(BaseCommand):
    help = "Download the upstream LLM catalogs and regenerate .agentone/providers as JSON."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--offline",
            action="store_true",
            help="rebuild from the cached raw sources without network access",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="report changes without writing or deleting files",
        )
        parser.add_argument(
            "--no-prune",
            action="store_true",
            help="keep generated JSON files that are no longer produced by the sources",
        )
        parser.add_argument(
            "--root",
            type=Path,
            default=None,
            help="manifest root containing providers/ and models/ (default: AGENTONE_ROOT)",
        )
        parser.add_argument(
            "--cache-dir",
            type=Path,
            default=None,
            help="raw source cache directory (default: docs/free-tier-verification/var/provider-catalog)",
        )
        parser.add_argument(
            "--skip-model-lists",
            action="store_true",
            help=(
                "do not query provider /models endpoints; cached model-list payloads "
                "are not replayed either"
            ),
        )
        parser.add_argument(
            "--model-list-workers",
            type=int,
            default=8,
            metavar="N",
            help="parallel provider /models requests (default: 8)",
        )
        parser.add_argument(
            "--age-cutoff",
            type=int,
            default=DEFAULT_AGE_CUTOFF_MONTHS,
            metavar="MONTHS",
            help=(
                f"drop models whose newest release/update date is older than this many "
                f"calendar months (default: {DEFAULT_AGE_CUTOFF_MONTHS}; 0 disables)"
            ),
        )
        parser.add_argument(
            "--knowledge-cutoff",
            type=int,
            default=DEFAULT_KNOWLEDGE_CUTOFF_MONTHS,
            metavar="MONTHS",
            help=(
                f"drop models whose knowledge date is older than this many calendar months "
                f"(default: {DEFAULT_KNOWLEDGE_CUTOFF_MONTHS}; 0 disables)"
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        # pylint: disable=too-many-locals
        root = Path(options["root"]) if options["root"] else agentone_root()
        target_cache = Path(options["cache_dir"]) if options["cache_dir"] else cache_dir()

        bundle = fetch_sources(target_cache, offline=options["offline"])
        sources = bundle.available()
        if not sources:
            raise CommandError(
                "No catalog sources found. Run without --offline first, or check the cache "
                f"at {target_cache}."
            )

        providers, models = build_dataset(
            bundle,
            age_cutoff=options["age_cutoff"],
            knowledge_cutoff=options["knowledge_cutoff"],
        )

        model_list_line = ""
        if not options["skip_model_lists"]:
            credentials = resolve_credentials(providers)
            bundle.provider_models = fetch_provider_model_lists(
                providers,
                target_cache,
                offline=options["offline"],
                workers=max(1, options["model_list_workers"]),
                credentials=credentials,
            )
            if bundle.provider_models:
                # Rebuild so discovered models participate in version
                # consolidation and the date/API filters.
                providers, models = build_dataset(
                    bundle,
                    age_cutoff=options["age_cutoff"],
                    knowledge_cutoff=options["knowledge_cutoff"],
                )
            authenticated = sum(
                1
                for cached in bundle.provider_models.values()
                if isinstance(cached, dict)
                and (cached.get("_meta") or {}).get("auth") not in (None, "", "none")
            )
            model_list_line = (
                f"\n  model lists: {len(bundle.provider_models)} cached payloads "
                f"({authenticated} authenticated)"
            )

        summary = sync_dataset(
            providers,
            models,
            root,
            dry_run=options["dry_run"],
            prune=not options["no_prune"],
            updated_at=generation_timestamp(),
        )

        common_card_count = len({model_slug for _, model_slug in models})
        self.stdout.write(
            f"Catalog from {len(sources)} sources: {', '.join(sources)}\n"
            f"  cutoffs:     age={options['age_cutoff']}mo, knowledge={options['knowledge_cutoff']}mo"
            f"{model_list_line}\n"
            f"  providers:   {len(providers)}\n"
            f"  model files: {len(models)} offerings, {common_card_count} common cards\n"
            f"  files:       {summary['total_files']} "
            f"({summary['written']} written, {summary['unchanged']} unchanged, "
            f"{summary['removed']} pruned)"
        )
        for error in bundle.manifest.get("errors") or []:
            self.stderr.write(f"  warning: {error} (cached payload used)")
        for path in summary["removed_examples"]:
            self.stdout.write(f"  removed: {path}")
        if options["dry_run"]:
            self.stdout.write("  dry run: no files changed")
