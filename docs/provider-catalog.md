# Provider/model catalog generation

The upstream discovery data is downloaded and normalized by code rather than
by research scripts. The code lives in `registry/catalog/` (next to
`registry/sources/` and `registry/loader/`), because it produces canonical
`.agentone/` data for the same registry pipeline. `.agentone/scripts/` is only
for agent-callable UI tools, and `docs/` is documentation only.

The opencode models fixture is the **base set**: the providers and models it
lists decide which cards exist. The two free-LLM catalogs are a **second pass**
that only adds providers and models opencode misses; they never overwrite an
opencode record. A final **discovery pass** asks each generated provider's own
`/models` endpoint (authenticated when a credential is available) and adds any
models it reports that the feeds miss.

## Run it

```bash
venv/bin/python manage.py refresh_catalog                 # download + rebuild base dataset + provider model lists
venv/bin/python manage.py refresh_catalog --offline       # rebuild from cache (replays cached model lists)
venv/bin/python manage.py refresh_catalog --dry-run       # report changes only
venv/bin/python manage.py refresh_catalog --skip-model-lists  # feeds only, no provider /models probes

venv/bin/python manage.py refresh_free                    # extract free-offering candidates
venv/bin/python manage.py refresh_free --offline          # reuse cached provider /models payloads
venv/bin/python manage.py refresh_free --skip-model-lists # ignore provider /models discovery

venv/bin/python manage.py merge_free_reviews --root .agentone  # write reviewed .agentone/free/
```

Options: `--root` (manifest root, default `agentone_root()`), `--cache-dir`
(raw upstream payloads), `--candidates-dir` (generated leads), `--no-prune`,
`--skip-model-lists`, `--model-list-workers` (parallel probes, default 8).

Raw payloads are cached in
`docs/free-tier-verification/var/provider-catalog/` and generated leads plus
curated reviews in `docs/free-tier-verification/var/free-tier/` (re-creatable
state inside the checkout, Git-ignored; see [folders.md](folders.md)). The cache
manifest records the URL, fetch time, status and (for provider model lists) the
credential source label of each source; a failed download leaves the last cached
payload in place and is reported as a warning.
The FreeLLMAPI feed is signature-verified and must remain the public `monthly`
tier.

Sources:

| Source | Payload | Used for |
|---|---|---|
| `opencode-models-api` | `<provider>.models` fixture | base set of providers/models; richest metadata (dates, reasoning options, cost, capabilities) |
| `freellmapi-catalog` | `platforms[]`, `models[]`, `quirks[]` | only providers/models opencode misses; quotas, ranks, quirks |
| `awesome-free-llm-apis` | `providers[]` | only providers/models the earlier passes miss; provider URL/description, free-tier roster |
| `provider-models-api` | each provider's own `/models` response | models the feeds miss; authenticated when a key exists (see below) |

## Output layout

```
.agentone/
├── providers/
│   ├── <provider>.md                    # existing curated research (unchanged)
│   └── <provider>/
│       ├── <provider>.json              # provider identity
│       └── <model>.json                 # thin provider offering record
├── models/
│   ├── <model>.json                     # generated common model card
│   └── favorites.yaml                   # curated favourites (unchanged)
└── free/                                # final reviewed free dataset (versioned)
    ├── index.json                       # reviewed counts + provider index
    └── <provider>.json                  # candidates with verdict/conditions

docs/free-tier-verification/var/free-tier/  # dev inputs (re-creatable, Git-ignored)
├── candidates/
│   ├── index.json                       # source/count/provider index
│   └── <provider>.json                  # one provider's free-offering leads
└── reviews/
    └── <provider>.json                  # curated agent verdicts
```

The generated dataset separates the model from its providers. One common card
per canonical model lives at `models/<slug>.json`; each provider-local file is a
thin offering that references it. Every generated file has
`"_generated_by": "registry.catalog"`. Pruning is marker-based: only generated
JSON that is no longer produced by the sources is deleted; markdown research
cards, hand-written JSON, `favorites.yaml` and empty-but-manual directories are
left alone. Stale provider directories are removed once empty.

Writes are atomic and byte-stable (`sort_keys=True`, UTF-8, trailing newline),
so repeated runs produce identical files.

### Provider record

`providers/<slug>/<slug>.json` carries the merged identity: `slug`, `name`,
`api_base`, `api_base_source` (when promoted/filled), `url`, `doc`, `env`,
`npm`, `description`, `catalog_version`, provider `quirks`, `model_count`,
plus `aliases` and `sources` provenance.

### Common model card

`models/<slug>.json` carries everything that belongs to the model itself:
`slug`, `name`, `canonical_id`, `family`, `developer`, `description`,
`release_date`, `last_updated`, `knowledge_cutoff`, `reasoning`,
`reasoning_options`, `tool_call`, `interleaved`, `structured_output`,
`temperature`, `modalities`, `open_weights`, `context_window` and
`max_output_tokens` baselines, `status`, leaderboard identity/rank, catalog
intelligence/speed/size ranks, `aliases`, `variants` (collapsed slugs) and the
`source_names` that contributed.  When providers disagree, the value comes from
the record whose provenance has the highest `SOURCE_PRIORITY`; ties break on
provider slug.  The card is written once no matter how many providers serve the
model.

### Provider offering record

`providers/<provider>/<model>.json` references the card with `model: <slug>` and
carries only what is provider-specific: `provider`, `provider_model_id` (plus
every `provider_model_ids` string the provider uses), pricing (`cost`/`pricing`),
`limit`, rate/quota labels, free evidence (`premium_since`, `quota_label`,
`catalog_quirks`, ...), per-provider `endpoint`, and the provider's own
`sources`.  A provider that genuinely differs from the common card keeps an
explicit override — a different `name`, `context_window` or
`max_output_tokens`; identical values are omitted.  When a model slug equals
its provider slug (for example `morph/morph`), the offering is written to
`<model>.model.json` so it cannot overwrite the provider record.

The same model may have an offering under several providers: opencode's curated
set stays authoritative for the common card, and free-catalog data is only
added where opencode has no record.  The loader reconstructs the same
`AiModel` + `AiModelOffering` rows the database already uses, and also accepts
legacy full provider-local records when no common card exists.

## Normalization

Model IDs are lowercased, namespaced IDs are normally reduced to their final
segment (`openai/gpt-oss-120b`, `@cf/meta/llama-3.2-1b`,
`accounts/.../models/...`), region/vendor prefixes are removed, separators are
unified and access suffixes (`:free`, `-free`, `-preview`, `-beta`,
`-experimental`) are dropped. Access/mode colon tags (`:free`, `:batch`,
`:thinking`, `:low`, `:max`, ...) are dropped, while size, quantization and
context tags are kept and joined with `-` (`mistral:7b` → `mistral-7b`,
`llama3.2:3b` → `llama3-2-3b`).

A final segment that is only a lane/variant token keeps its namespace, so
`z-image/base` → `z-image-base`, `vaaya/cheap` → `vaaya-cheap`,
`openrouter/free` → `openrouter-free` and `openai/chat-latest` →
`openai-chat-latest`. Without this, unrelated products collapse onto generic
cards named `base`, `cheap` or `free`. When the raw ID has no namespace at all
but is generic, the reporting provider is used instead (`auto` from AIHubmix →
`aihubmix-auto`, `search` from Moark → `moark-search`).

Known org prefixes written with a dash instead of a slash (`zai-org-`, `z-ai-`,
`zai-`, `moonshot-`) are stripped the same way, so `zai-org-glm-4.6` and
`zai-org/glm-4.6` both become `glm-4-6`. Hyphenated org namespaces joined with
a dot (`aion-labs.aion-2-0`) are stripped too; version dots (`claude-3.5`,
`dots.ocr`) are left alone. Dots before version numbers become
dashes (`GLM-5.3` → `glm-5-3`). All raw IDs
remain in `aliases`, so nothing is unrecoverable. See
`registry/catalog/normalize.py` for the exact rules and the explicit provider
alias table.

When sources disagree, a fixed priority decides the stored value:
`opencode-models-api` → `freellmapi-catalog` → `awesome-free-llm-apis` →
`provider-models-api`. The merge never guesses: absent values stay absent.
`sources` keeps one entry per provider-side ID: if several feeds report the same
`(provider, raw_id)` pair, the highest-priority feed wins and the duplicate is
collapsed (different raw IDs remain as separate provenance entries).

### Version consolidation

Upstream feeds publish the same model repeatedly as dated builds, `vN` variants,
build/deployment suffixes and vendor-prefixed IDs. Before writing files,
`registry/catalog/versions.py` groups those IDs **within each provider** by their
clean base and keeps the newest dated variant as that provider's offering:

| Variants | Canonical card |
|---|---|
| `claude-3-5-sonnet-20240620`, `claude-3-5-sonnet-20241022`, `claude-3-5-sonnet-v2`, `anthropic-claude-3-5-sonnet` | `claude-3-5-sonnet.json` |
| `devstral-small-2505`, `devstral-small-2507`, `devstral-small-2512` | `devstral-small.json` |
| `qwen3-235b`, `qwen3-235b-a22b-instruct-2507`, `qwen3-235b-a22b-thinking-2507`, `qwen3-235b-a22b-fp8`, `qwen3-235b-a22b-instruct-2507-tee` | `qwen3-235b-a22b.json` |

The parser strips trailing dates in `YYYYMMDD`, `YYMMDD`, `YYYYMM`, `YYMM`,
`MMDD`, `MM-DD` and `MM-YYYY` forms, using the record's `release_date` /
`last_updated` to disambiguate `MMDD` from `YYMM`. It then strips an explicit
allowlist of build/mode/deployment tokens (`instruct`, `thinking`, `reasoning`,
`fp8`, `turbo`, `tee`, `tput`, `maas`, ...), plus `vN` and context-size suffixes.
Product tiers that are genuinely different models (`flash`, `pro`, `lite`,
`mini`, `coder`, ...) are deliberately not stripped. A tiny
`MODEL_BASE_ALIASES` table handles known abbreviations such as
`qwen3-235b` → `qwen3-235b-a22b`.

Stripping a version or modifier must not leave only a family/lane token. When
the computed base is generic (`deepseek`, `gpt`, `qwen`, `gemini`, ...), the full
slug is kept instead: `deepseek-v3-2` stays `deepseek-v3-2`, `qwen-turbo` stays
`qwen-turbo`, and `gpt-chat` stays `gpt-chat` rather than collapsing into
`deepseek` / `qwen` / `gpt`.

The newest variant supplies the fields; the older slugs are kept in `variants`
on the common card and all raw IDs remain in its `aliases`. The winning
variant's `provider_model_id` stays primary on the offering, and every raw ID
used by that provider is retained in its `provider_model_ids`. An exact-base
`canonical_id` is preferred when one exists.

### Date cutoffs

Both `refresh_catalog` and `refresh_free` accept `--age-cutoff MONTHS` and
`--knowledge-cutoff MONTHS`, measured as calendar months back from today:

- **age** uses the newest of `release_date` / `last_updated` (default **18**
  months),
- **knowledge** uses `knowledge_cutoff` (also read as upstream `knowledge`;
  default **24** months).

A model is dropped if **either** date is older than its cutoff, together with
its offerings; providers left with no offerings are dropped too. A missing date
is kept (missing data is not evidence of age), as is a model with no date at
all. Pass `0` to disable either check. The defaults live in
`registry/catalog/dates.py`; the same cutoffs apply to the base catalog and to
free-candidate extraction.

Provider model-list entries feed the same check. `registry/catalog/dates.py`
derives canonical dates from explicit `release_date` / `last_updated` /
`knowledge` (or `knowledge_cutoff` / `cutoff_date`) fields, and otherwise from
the OpenAI-style `created` epoch timestamp (seconds or milliseconds). A
timestamp repeated identically on every row of one provider is treated as a
placeholder, not a release date, so it neither drops models nor churns files. A
generic `updated` row timestamp is deliberately ignored (it usually means the
provider refreshed the row, not the model) so it cannot defeat the age cutoff.
Undated entries remain subject to the missing-date policy above.

### Usable-API filter

AgentOne can only use a provider it can call, so providers without a single API
URL are not written. A provider is kept when it has a top-level `api_base`
(`api` from opencode, `baseUrl` from the awesome feed), when its `npm` runtime
has a pinned public SDK default (`registry/catalog/normalize.py` →
`SDK_DEFAULT_API_BASES`), or when all of its offerings share one model-level
endpoint. The latter two are promoted to `api_base` and tagged with
`api_base_source` (`sdk-default` / `offering-endpoint`). With the current feeds
this restores 11 opencode providers that omit `api` but ship a fixed default,
including Anthropic (`@ai-sdk/anthropic` → `https://api.anthropic.com/v1`).
Packages that need account/project-specific URLs (Azure, Bedrock, Vertex, SAP,
...) have no pinned default and remain dropped, as do providers with conflicting
per-model endpoints (for example `azure-cognitive-services`) and models left
with no provider.

After opencode base selection, free-catalog additions, version consolidation,
the date cutoffs and the API filter, the feeds alone produce roughly **94
providers, 1,919 provider offerings and 632 common model cards** (2,645 JSON
files including provider identity files) with the default 18/24-month cutoffs
today. These counts move with the cutoffs and with today's date, and provider
model-list discovery adds more (see below). All base-catalog providers have a
non-empty `api_base`; the two account-scoped free-created gateways are the only
exception (and Cloudflare is explicitly out of scope for now).

### Provider model-list discovery

`refresh_catalog` and `refresh_free` ask each generated provider for its own
model list (`{api_base}/models`, or the provider-specific `/v1beta/models` for
Google). The probe is best-effort: a failure is recorded in the cache manifest
and never aborts a rebuild. On a `401`/`403` the request is retried
anonymously, so gateways that publish `/models` publicly are still discovered
even when a stored key is stale.

Requests authenticate with the first credential found for that provider:

1. an enabled `ApiKey` row for the matching DB provider (or its
   `default_api_key`),
2. an environment variable named in the provider record's `env` list — only
   token-like names (`*_KEY`, `*_TOKEN`, `*_PAT`, ...); settings such as
   `GOOGLE_VERTEX_PROJECT`, `CLOUDFLARE_ACCOUNT_ID` or
   `GOOGLE_APPLICATION_CREDENTIALS` are ignored,
3. the curated `default_api_key` on the record (for example OpenCode Zen's
   `public`).

The default header is `Authorization: Bearer`. Google's Generative Language
API uses `x-goog-api-key`; Anthropic uses `x-api-key` plus
`anthropic-version: 2023-06-01`. Keys are **never** written to the dataset or
the cache: the cached `_meta` records only the credential source label (`db`,
`env:VAR`, `provider-default`, `anonymous-fallback`, ...). Resolution lives in
`registry/catalog/credentials.py`; the DB lookup degrades to env/default
credentials on a fresh checkout with no tables.

Discovered models are the **lowest-priority** source: they only create records
the curated feeds miss and fill missing name/context/output fields without
overwriting an opencode, FreeLLMAPI or awesome value. Their release/update and
knowledge dates go through the same age/knowledge cutoffs as every other
source; an entry with no usable date stays under the documented missing-date
rule. A cached payload for a provider that is no longer in the dataset is
ignored, so the cache cannot resurrect a pruned provider. `--skip-model-lists`
disables the probes; an `--offline` run replays the cached payloads without
touching the network.

Every generated provider and model file also carries `catalog_updated_at`, a UTC
ISO-8601 timestamp of the last generation pass that actually changed that
record. It is distinct from a model's upstream `last_updated` (release/update
date). Unchanged files keep their previous stamp, so rerunning either command
does not rewrite the dataset or churn timestamps. OpenAI-style `/v1/models`
feeds that echo the fetch time in `created` (for example OpenCode Zen/Go) are
treated the same way: the first value written for a record is kept, so a fresh
fetch with only a new `created` value is not a content change.

## Free-offering extraction (part 1)

`registry/catalog/free.py` + `venv/bin/python manage.py refresh_free` write a
deterministic set of files under
`docs/free-tier-verification/var/free-tier/candidates/`: a small `index.json` plus one
`<provider>.json` per provider. It is **extraction only**: no `free` verdict
and no `conditions` are derived. Part 2 (agent-driven verification) consumes
these files provider by provider; part 3 tests the result.

Sources used:

- `opencode-live-models` — the live `/v1/models` response. Models with an
  explicit `-free`/`:free`/`/free` marker or an all-zero cost are extracted,
  together with capabilities, limits and API base URLs.
- `opencode-models-api` — the curated fixture; the same free markers and
  zero-cost rule apply.
- `freellmapi-catalog` — the signed public **monthly** feed. Every model is a
  lead; `limits`, `monthlyTokenBudget`, ranks, `enabled`, vision/tool hints and
  resolved quirks are preserved. The structured `limits` object is normalized by
  dropping nulls, and `monthlyTokenBudget` is parsed for additional numeric
  quotas.
- `awesome-free-llm-apis` — every listed model is a lead; provider description,
  `rateLimit`, context/max-output labels and modality notes are preserved. The
  free-text `rateLimit` is also parsed into numeric quotas.
- `provider-models-api` — a best-effort `GET {api_base}/models` pass over the
  generated providers, authenticated when a credential is available (see
  “Provider model-list discovery” above). Payloads are cached under
  `docs/free-tier-verification/var/provider-catalog/model-lists/` with a
  manifest; the main catalog keeps every ID the provider reports, while free
  extraction keeps only IDs carrying a free marker. Auth failures are recorded,
  not fatal, and `--offline` replays the cache.

The free files are deliberately thin. Each provider document carries the
generation marker, `provider`, `schema_version`, `sources`, `name`, provider-level
`signals` and `candidate_count` once. Each candidate carries only `model`
(canonical slug), `model_name`, `provider_model_id` (the exact string to send as
`model` in an API call) and optional free-tier `limits`. The matching offering
is always `providers/<provider>/<model>.json` and the model facts live on
`models/<model>.json`; per-candidate `provider`, `model_file`, `signals`,
`source_names`, `slug` and other evidence are no longer repeated there.
Model-level data is moved into the regular common card/offering (except
free-tier `limits`, which stay on the candidate). If no record exists it is
created with `generated_from: "free-candidates"`; if it already exists the
canonical values win and any genuinely new evidence is stored under
`candidate_evidence` (`facts`, `raw`, `sources`, IDs, variants, API bases). When
several leads resolve to the same raw model ID, they are merged into one model
file instead of creating near-duplicates. The main `refresh_catalog` pass
preserves that nested evidence, so the two commands are idempotent in either
order. Every file is byte-stable and overwritten atomically; stale generated
files (including the old single `candidates.json`) are pruned, while
hand-written JSON is never clobbered.

Quota parsing lives in `registry/catalog/normalize.py` and is shared by the base
and free builders. It handles compact units (`20 RPM`, `500K TPM`), word units
(`200 req/hr`, `1,000 requests/month`, `20k tok/day`, `1 concurrent request`),
scales (`K`/`M`/`B`) and qualifiers (`/model`, `per IP`, `/account`). The
canonical keys are `rps`/`rpm`/`rph`/`rpd`, `tps`/`tpm`/`tph`/`tpd`, plus
`requests_per_month`, `tokens_per_month`, `concurrency` and qualified variants
such as `rpd_model` / `rpm_ip`. A leading `~` is ignored and treated as an
exact value. Structured FreeLLMAPI `limits` win over values parsed from labels.
Currency budgets (`$0.25/week`), credit labels, ranges, non-request units and
qualitative text are deliberately **not** parsed; the original label remains in
`rate_limit_label` / `quota_label` and the full payload in `raw`. Numeric
quotas belong to the free offering, not the model: they are written only to the
`limits` field of the matching cached `candidates/<provider>.json` candidate and
are never stored on provider/model JSON files.

API bases are filled from three local sources before writing: the base provider
record (`catalog-provider`), the curated `.agentone/providers/*.md` research
cards (`curated-provider-cards`), and a small table of documented static bases
in `registry/catalog/cards.py` (`provider-docs`, each entry carrying its source
URL). Account-specific gateways such as Cloudflare AI Gateway and GitLab Duo
have no reusable base and are deliberately left without one.

A small set of provider fields is agent-curated and preserved across both
writers: `description`, `setup_instructions`, `url`, `api_key_url`,
`default_api_key`, `doc`, `litellm_prefix`, `wire` and `research_sources`. The
task files in `docs/free-tier-verification/` fill these in place on
`.agentone/providers/<provider>/<provider>.json`; all generated fields are
rewritten normally. `litellm_prefix` stays absent for OpenAI-compatible/custom
base endpoints; when present it must be an exact native LiteLLM provider key,
not a display slug or a value with a trailing slash.

With the cached sources and the default 18/24-month cutoffs this produces one
candidate file per provider plus `index.json` in the free-tier cache, and
creates model files for free offerings that were not in the base catalog. The
exact counts depend on the cutoffs, on today's date, and on which provider
model lists are cached or reachable with credentials.

## Scope / next step

The base catalog and free-candidate extraction only gather data. They do
**not** decide what is free: raw costs, quota labels, limits and
`premium_since` are stored as reported, but no `free` or `conditions` field is
derived. That verdict needs the agent-driven verification pass (part 2) and
then testing (part 3).

Copy/paste task files for those passes are in
[`docs/free-tier-verification/`](free-tier-verification/README.md).
`02-provider-metadata.md` enriches allowlisted curated fields on provider JSON
files; `03-verify-free-tier.md` writes free-tier verdicts to
`docs/free-tier-verification/var/free-tier/reviews/<provider>.json`. Neither task edits
generated model files or the reviewed dataset in `.agentone/free/`.

The curated reviews are merged by a deterministic, human-run command:

```bash
venv/bin/python manage.py merge_free_reviews --root .agentone
```

It validates every cached review file and writes the final `.agentone/free/`
dataset from `candidates/` plus `reviews/` in the free-tier cache. Errors block
writing; warnings (unreviewed candidates, unknown keys, stale dates) are
reported and can be promoted with `--strict`. `--dry-run` validates without
writing. The dataset is rebuilt from scratch, so a deleted review removes its
verdict on the next run. `--prune-stale` removes stale review entries (and
whole review files with no generated provider) from the cache; `--dry-run`
reports what would be removed. It never touches the database. `refresh_free`
only refreshes the cached candidates; it never overwrites the reviewed dataset.

`reload_all` loads the generated JSON dataset into the database through
`registry/loader/load_providers_json.py`. It reads each
`.agentone/providers/<provider>/<provider>.json` provider record and the thin
`<model>.json` offering records beside it, reads the common cards under
`.agentone/models/`, merges the candidates/verdicts from `.agentone/free/`, and
upserts `ApiProvider`, `AiModel` and `AiModelOffering` rows. A full legacy
provider-local model record still loads when no common card exists. Exact
`leaderboard_rank` integers and `leaderboard_rank_estimated: "~N"` strings both
land in the sortable `AiModel.leaderboard_rank` integer, with
`leaderboard_rank_is_estimate` set for the latter. The legacy markdown loader
remains as a fallback for installations that still carry `*.md` research cards.

Free offerings come from several signals, strongest first: a reviewed `free`
verdict (with its conditions and verification date), a `rejected` /
`payment_gated` verdict (clears the flag), then the model record's explicit
`isFree` flag, zero prompt/completion pricing or a `:free` model-id lane. Bare
candidates with no evidence leave any previously curated free state untouched,
so a reload never silently drops verified free tiers that have not been
re-reviewed yet.

## Model leaderboard ranks

`venv/bin/python manage.py sync_model_ranks --root .agentone` downloads the
current LMArena ratings and ZeroEval benchmark scores and rebuilds a
deterministic `leaderboard.csv` under
`docs/free-tier-verification/var/free-tier/leaderboard/`. It maps
leaderboard IDs onto canonical model slugs (exact, normalized, then provider
aliases) and writes `leaderboard_id` plus `leaderboard_rank` once onto the common
model card for a matched model. Rank fields are curated overlays: catalog
regeneration preserves them (legacy datasets without common cards still get the
overlay on each provider record).

Not every catalog model has a leaderboard entry, so the command also writes the
tracked, editable table [`docs/model-ranks.md`](model-ranks.md). It has one row
per canonical model (941 today), sorted by model name with vendor prefixes and
provider annotations ignored, and an empty `rank` cell where no leaderboard
entry was found. An agent can research those gaps and
fill in an exact rank or an estimate such as `~120`, then:

```bash
venv/bin/python manage.py sync_model_ranks --root .agentone --import
```

imports only the filled cells back into the model JSON files. Filled cells are
also preserved by later refreshes; blank cells are re-derived from the live
leaderboard. `--offline` reuses cached data, `--export` regenerates the table
from ranks currently in the model files, and `--dry-run` reports without writing.
The ZeroEval token comes from `$ZEROEVAL_API_KEY` (or `--token`).
