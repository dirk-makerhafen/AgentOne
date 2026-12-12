# Free-tier research (current workflow)

The old `docs/free-tier-research/` tree — hand-written provider/model cards,
raw snapshots and one-off generator scripts — has been removed. Free-tier
research now runs through deterministic management commands plus five
self-contained agent task files, and the result is a versioned JSON dataset.

Two rules to keep straight:

1. Commands generate **leads**, not verdicts.
2. Agents curate **reviews**, not generated files. Only a command writes the
   final dataset.

## At a glance

| What | Where | Who writes it |
|---|---|---|
| Upstream provider/model records | `.agentone/models/<model>.json` (common card) + `.agentone/providers/<provider>/*.json` (offerings) | `refresh_catalog`, `refresh_free` |
| Free-candidate leads (re-creatable, Git-ignored) | `docs/free-tier-verification/var/free-tier/candidates/` | `refresh_free` |
| Curated verdicts (re-creatable, Git-ignored) | `docs/free-tier-verification/var/free-tier/reviews/` | agent task files `03`/`04`/`05` |
| Final reviewed dataset (versioned) | `.agentone/free/` | `merge_free_reviews` only |
| Provider metadata curated in place | allowlisted keys in `.agentone/providers/<provider>/<provider>.json` | agent task files `02`/`05` |
| Leaderboard ranks | common model cards + `docs/model-ranks.md` | `sync_model_ranks` |

Run everything from the repository root with the repo venv. None of the
research commands need the database; only the final `reload_all` does.

## 1. Regenerate the catalog and the candidate leads

```bash
venv/bin/python manage.py refresh_catalog                 # download + rebuild base dataset
venv/bin/python manage.py refresh_free                    # extract free-offering leads
venv/bin/python manage.py merge_free_reviews --root .agentone --dry-run  # check current state
```

Useful flags: `--offline` rebuilds from cached payloads, `--dry-run` reports
without writing, `--no-prune` keeps stale generated JSON, and
`refresh_free --skip-model-lists` skips live `/v1/models` discovery. The
discovery pass authenticates with an enabled DB key, the provider's documented
env var, or its keyless default, so authenticated model lists are visible too.
`--root`, `--cache-dir` and `--candidates-dir` override the defaults.

Raw upstream payloads land in
`docs/free-tier-verification/var/provider-catalog/`; generated leads land in
`docs/free-tier-verification/var/free-tier/candidates/`. Both trees are
re-creatable and Git-ignored (see [folders.md](folders.md)). For the sources,
output schema and normalization rules, see
[provider-catalog.md](provider-catalog.md).

A candidate looks like this:

```json
{
  "model": "kimi-k2-5",
  "model_name": "Kimi K2.5",
  "provider_model_id": "kimi-k2.5",
  "limits": { "rpm": 30 }
}
```

`model` is the canonical slug and filename; `provider_model_id` is the exact
string used in an API call. A candidate is only a lead: it may be stale,
payment-gated or wrongly mapped.

## 2. Work a batch of tasks

Point an agent at one file at a time in
[`docs/free-tier-verification/`](free-tier-verification/README.md). Each file
is self-contained and names its inputs, its output and its rules. Set
`PROVIDER` to the provider slug (for example `groq`) when the task needs one.

| Step | Task file | Writes |
|---|---|---|
| Pick the next providers | [`01-plan-batch.md`](free-tier-verification/01-plan-batch.md) | nothing |
| Fill in provider metadata | [`02-provider-metadata.md`](free-tier-verification/02-provider-metadata.md) | curated keys in `.agentone/providers/<provider>/<provider>.json` |
| Verify one provider's free tier | [`03-verify-free-tier.md`](free-tier-verification/03-verify-free-tier.md) | `docs/free-tier-verification/var/free-tier/reviews/<provider>.json` |
| Audit one review | [`04-audit-review.md`](free-tier-verification/04-audit-review.md) | the same review file |
| QA the batch | [`05-qa-batch.md`](free-tier-verification/05-qa-batch.md) | curated fields and review files only |

Normal order per provider: `01` → `02` → `03` → `04`, then `05` for the whole
batch. Prioritize providers with no review, reviews older than 30 days,
missing metadata, then the largest candidate count.

### Metadata (`02`)

Only these keys may be curated in a generated provider file:
`description`, `setup_instructions`, `url`, `api_key_url`, `default_api_key`,
`doc`, `litellm_prefix`, `wire`, `research_sources`. Do not edit `_generated_by`
or any other generated field. Omit unverifiable fields; never write `null`
placeholders. `default_api_key: "public"` is only for a documented keyless free
path. `litellm_prefix` is optional: absence means OpenAI-compatible routing via
`openai/` plus the provider's `api_base`. Only set it to an exact native LiteLLM
key (no trailing slash, no invented slug), and leave it unset when a custom
`api_base` is needed — a prefix makes the caller ignore that base.

### Verification (`03`)

Research the provider and every candidate, then write one review file with:

- `provider`, `name`, `reviewed_at`, and a `sources` list of official URLs;
- `api_base` with `status` of `verified`, `changed` or `unverifiable`;
- optional provider-wide `limits`;
- a `models` map with exactly one entry per generated candidate.

Verdicts are `free`, `payment_gated`, `rejected` or `needs_followup`. `free`
and `payment_gated` entries need `provider_model_id`, `conditions`, `verified`
and `source_ids` (`payment_gated` also needs `gate`); `rejected` and
`needs_followup` need `reason`, `verified` and `source_ids`. Use canonical flat
limit keys (`rpm`, `rpd`, `tpm`, `tpd`, `concurrency`, qualified forms such as
`rpd_model`, …). Never put money values or arithmetic-derived numbers in a
limit, and never add `_generated_by` to a review. The full schema and examples
are in task file `03`.

### Audit and QA (`04`, `05`)

`04` checks one review against the generated candidate file and its sources;
`05` checks the whole batch before integration. Fix only curated fields and
review files. A `free` verdict must rest on official evidence, not a generated
signal, a zero-cost fixture or a discovery-list claim.

## 3. Merge, load and refresh ranks

```bash
venv/bin/python manage.py merge_free_reviews --root .agentone   # write versioned .agentone/free/
venv/bin/python manage.py reload_all .                          # load manifests into the DB
venv/bin/python manage.py sync_model_ranks --root .agentone     # adjacent rank research
```

`merge_free_reviews` rebuilds `.agentone/free/` from `candidates/` plus
`reviews/`. Never edit that directory by hand. Errors block the write;
unreviewed candidates are warnings. Use `--dry-run` to validate without
writing and `--strict` to make warnings fatal. `--prune-stale` removes review
entries whose model no longer exists (or whose provider-model-id changed) and
review files whose provider has no generated candidates; combine it with
`--dry-run` to preview the cleanup. `--candidates-dir`, `--reviews-dir` and
`--output-dir` override the defaults (handy for isolated test runs).

`sync_model_ranks` downloads LMArena/ZeroEval data into the same Git-ignored
cache and maintains the editable [`docs/model-ranks.md`](model-ranks.md) table.
Research a blank or `~N` rank there, then run
`venv/bin/python manage.py sync_model_ranks --root .agentone --import` to apply
it. The ZeroEval token comes from `$ZEROEVAL_API_KEY` or `--token`.

## What counts as free

Include usable LLM API inference without payment, even with quotas, RPM/RPD
limits, limited free tokens, selected free models, or account/API-key
registration. Exclude payment-required trials, one-time signup or promotional
credits with no standing tier, free web/chat without a free API, models free
only under a paid subscription, and services that require payment to obtain
API access.

Discovery sources are **leads only**, never proof: Free-LLM, FREE-LLM-API-
Provider, freellms.org, the FreeLLMAPI monthly catalog and OpenCode Zen's
public docs. Verify each claim against official provider docs, pricing/free-
tier pages, public `/v1/models` responses or a safe live request. Prefer the
newest authoritative source and note conflicts.

## Related docs

- [free-tier-verification/README.md](free-tier-verification/README.md) — the task files and data layout
- [provider-catalog.md](provider-catalog.md) — upstream sources and generated JSON schema
- [model-ranks.md](model-ranks.md) — leaderboard rank overlay
- [folders.md](folders.md) — where caches and versioned data live
