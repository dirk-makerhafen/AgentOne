# Optimisations backlog — CPU / DB load under parallel tasks

Recorded 2026-12-14 after investigating saturation under ~10–20 parallel
agent tasks (MariaDB and Daphne each pegging a core, most of the 32 Celery
prefork workers at 25–30% CPU, load average ~19).

Live evidence at the time: 12s sampling of MariaDB
`information_schema.PROCESSLIST`, table row estimates (`querymessagepart`
~19M, `querymessage` ~10.6M, `agenttaskrun` ~4M, `agenttaskcall` ~2.8M,
`genericcontent` ~1.1M), and a code-level hot-path audit. Those row counts
come from the live database and cannot be re-checked from the code — treat
them as a dated snapshot, not a current measurement.

This file contains only open items (completed fixes are removed as they
land). Items are ranked roughly by (impact × frequency) / effort.

## How to read this file

Each item is a **Problem → Proposed fix** block, followed by a short
*Verification* note recording what was re-checked in the code on
2026-12-14 (file paths and line ranges below are from that check).
✅ = confirmed as described. ⚠️ = confirmed with corrections — read the
note, the original wording was wrong or stale in the stated respect.

Corrections found during verification, up front:

- **Item 6:** neither `get_result()` loop calls `refresh_from_db()` — both
  sleep on the in-memory `self.status`. The loops are still blocking polls,
  but not DB polls; see the item for what that means.
- **Item 6:** `prefetch=1` does not appear anywhere in `config/` or
  `server/management/`. Check the actual worker launch flags before
  relying on it — the parked-worker argument stands on the blocking loop
  itself.
- **Item 9c:** the dashboard issues **5** uncached `count()`s, not 6.
- Several paths/line ranges in the original were stale (routing, composer,
  header aggregates). Updated references are inline below.

---

## Backlog

### 1. Tick scheduler: add composite indexes for the tick filters

**Problem**

`server/tasks/tick_scheduler.py` runs 14 routines every 10 seconds (lock,
watermark, throttles, `.only()` narrowing, outcome `LIMIT`, and the batched
release/propagate/reconcile probes are already done). What remains is index
support: the tick filters only have single-column indexes to work with, so
at ~2.8M `agenttaskcall` rows the release/verify/reconcile passes degrade
as the tables grow.

The three filters that need support:

- **Release passes** filter `AgentTaskCall` by `status_detail` plus due
  time (`dont_start_before`), ordered by `priority`. Today there are only
  single-column indexes on `status` and `status_detail`
  (`server/models/tasks/agent_task_call.py:115-116`) and no composite index
  at all.
- **Verify pass** selects `WorkItem(status=IN_REVIEW, verify_status IS NULL)`
  (`tick_scheduler.py:1515`); the **outcome pass** selects
  `status=IN_PROGRESS` with a terminal root task (`:1441`). `WorkItem` has
  a single-column index on `status` (`work_item.py:76-81`) and its `Meta`
  declares only `ordering` — no composite index for either pass.
- **Reconcile pass** scans `CollectionItem(reconciled_at IS NULL)` every
  tick (`tick_scheduler.py:1188`). `CollectionItem` is indexed only by
  `created_at`, `score`, and `(collection, score)`
  (`collection_item.py:49-53`); `reconciled_at` is unindexed.

**Proposed fix**

Add three composite indexes (each with a migration, each checked with
`EXPLAIN` against a production-sized copy before shipping):

- `AgentTaskCall(status_detail, dont_start_before, priority)`
- `WorkItem(status, verify_status)`
- `CollectionItem(reconciled_at)`

**Verification:** ✅ Confirmed — filters and current index sets read
directly from the models and `tick_scheduler.py` cited above.

---

### 2. Immutable/version rows: permanent per-PK cache

**Problem**

A family of models cannot change once created: their `save()` raises
`ValidationError` if a pk already exists. That includes the version records
— `AgentVersionModel`, `TaskDefinitionVersion`, `SkillModelVersion`,
`SessionVersionModel` — and `SettingsModel` snapshots
(`server/models/settings.py:55-58`).

`GenericContent` is in the same spirit but not identical: rows are
addressed by sha256 (`server/models/content.py:80`), so `content` and
`content_type` never change for a given pk — but `expires_at` *does* move,
via `extend_expired_at()` (`content.py:203-209`). A cache must therefore
exclude `expires_at` (or update it), not treat the whole row as frozen.

Today every lookup is a DB round-trip:

- One round-trip **per `GenericContent` ref per render**:
  `resolve_generic_content_refs` (`server/models/content.py:237-254`,
  the `.get()` is at `:247`) recurses through stored JSON and hits the
  database for each ref it unwraps. Callers include LLM-context building
  and chat rendering, so this runs on hot paths repeatedly.
- Agent/task versions are likewise re-resolved from the DB per turn.

Terminal `AgentTaskCall` / `AgentTaskRun` payloads (status `ENDED` /
terminal run status) are also immutable once ended, and equally cacheable.

**Proposed fix**

- Add a per-PK `lru_cache` (per worker process) or a Redis cache with no
  expiry for: the version models, `SettingsModel` snapshots,
  `GenericContent` (by sha256, excluding `expires_at`), and terminal
  call/run payloads.
- Evict only on delete. No other invalidation is needed — immutability is
  enforced by the models themselves, so a cached value can never go stale.
- For `GenericContent`, cache the resolved content value (`get()` result),
  not the row, so `expires_at` updates are unaffected.

**Status:** `GenericContent` caching landed 2026-12-15 (two-layer:
in-process `TTLCache`, 256 entries / 3600s TTL, in front of the shared
Django/Redis cache at the same TTL; prefill on create only; bulk fetch in
`resolve_generic_content_refs` — one DB query per cold payload regardless
of ref count; all layers fail open to the DB). The version models +
`SettingsModel` landed the same day (per-process only, no Redis:
`server/models/immutable_cache.py` — deep-copied field snapshots in a
per-model `LRUCache(1024)`, fresh instance materialised per hit so
copy-on-write mutation can't poison the cache; populate on
save/`bulk_create`, evict on queryset `update`/`delete`/`bulk_update` and
instance `delete()`; rerouted `Session`/`Agent.get_version_model()`,
session/agent settings resolution, and the workflow TDV lookups through
it). Still open here: terminal call/run payloads.

**Verification:** ✅ Confirmed, with the `expires_at` caveat above
(the original text already noted it; the cache-value framing is new).

---

### 3. Catalog snapshot for routing and the composer (Redis, 30–60s TTL)

**Problem**

Two hot paths rebuild the full provider/model catalog from the database on
every invocation:

- **Routing.** `build_chain` (`runtime/routing/candidates.py:346-428`)
  starts from `_base_queryset` (`:232-283`): all enabled offerings joined
  to providers and models, with API keys prefetched. It then Python-scores
  every row (`score`, `:211`; `matches`, `:140`) on **every routing
  decision** — i.e. per LLM attempt, under exactly the parallel load this
  backlog is about.
- **Composer / model picker.** `composer_config`
  (`webui/features/chats/session_ui.py:338-341`) calls `model_groups()`
  and then `selectable_aimodels()` — and `model_groups()` itself calls
  `selectable_aimodels()` again (`runtime/session/aimodel_picker.py:118`).
  So one composer render scans the selectable catalog twice, including a
  per-model `health_blocks_calls()` check
  (`server/models/providers/health.py:67`) each time.

**Proposed fix**

- Build **one cached catalog payload** in Redis (30–60s TTL):
  enabled offerings + providers + enabled keys, with health/budget flags
  precomputed. Bump its version on `AiModel` / `AiModelOffering` /
  `ApiProvider` / `ApiKey` observable writes — publish events already fire
  on those models, so invalidation hooks exist.
- Serve both `build_chain` and the composer picker from the payload.
- Keep genuinely volatile data live (cooldowns, ACTIVE census, usage
  windows) — those are now single indexed queries and would go stale in a
  60s snapshot.
- Independently, dedupe the double `selectable_aimodels()` scan in
  `composer_config`: compute the usable set once and pass it to both
  consumers. This is worth doing even before the Redis snapshot lands.

**Status:** Landed 2026-12-15 (`runtime/routing/catalog_snapshot.py`).
One plain-dict payload (enabled offerings + providers + models + keys,
health status/`status_retry_at` included, `ApiKey.key` secrets and the
large display texts excluded) is cached in the shared Redis Django cache
for 45s under a versioned key, with a 5s in-process copy validated
against the shared version counter. `build_chain` (auto/profile, model
pin and model fallback) and the picker (`available_aimodels`,
`selectable_aimodels`, `model_groups`) both serve reconstructed real
model instances from it, so volatile checks — live ACTIVE census,
request windows, `is_rate_limited()`, key cooldowns — still hit the
database exactly as before. The version is bumped immediately on
observable writes to `AiModelOffering` / `AiModel` / `ApiProvider` /
`ApiKey` that touch snapshot-relevant fields (hooked in
`ObservableMixin.notify_observers`; volatile-only writes such as
`last_usage` and key cooldowns deliberately do not bump), and again on
commit inside explicit transactions; the TTL covers writes that bypass
the mixin (`QuerySet.update()`, `bulk_create`). All cache failures fail
open to a direct catalog build. `composer_config` now computes the
selectable set once and passes it to `model_groups(selectable=...)`.
Single-row lookups (strict offering/key pins, `set_aimodel_by_provider`)
remain live queries. Also fixed en route: a health-blocked pinned
offering no longer jumps ahead of healthy same-model siblings in the
`PIN_MODEL` chain (the score demotion now stands) — note
`FallbackDemotionTest` still fails for a pre-existing reason unrelated
to this change (its sibling key's default `budget=-1` fails the
payability check before health scoring; verified failing on the clean
tree as well).

**Verification:** ✅ Confirmed. Note the original cited
`aimodel_picker.py` without its `runtime/session/` prefix and the old
`candidates.py:232-428` range spans the helpers plus `build_chain`
(now `:346-428`).

---

### 4. ETag-before-render, plus three query-elimination fixes in the chat UI

These four are related: all are about work done on every SSE-triggered
refetch that turns out to be unnecessary. The first is a caching-shape
problem; the other three are plain redundant queries, fixable directly.

#### 4a. ETag is computed from fully rendered HTML (the 204 path saves no CPU)

**Problem**

`webui/core/components.py` renders first, asks questions later: `build()`
runs, `render_to_string()` produces the HTML (`:375`), *then* the ETag is
computed from that HTML (`:386`), and only then is a `204` returned if the
client's tag matches (`:388-390`).

So on every SSE-triggered refetch, the server pays the full build + render
cost even when nothing changed. The 204 saves bytes on the wire and a DOM
swap in the browser — it saves **zero CPU**.

**Proposed fix**

Check a cheap version token *before* rendering, and return 204 on a token
match:

- the observable publish sequence (already tracked in Redis), or
- `max(updated_at, id)` over the component's scope.

Alternatively (or additionally), cache the rendered HTML server-side keyed
by `(component, pk, params, token)`.

One constraint: keep CSRF masking out of any cached body — a body rendered
for one request must not be served to another if it embeds per-request
tokens.

**Status:** Landed 2026-12-15 (metadata-only ETag cache, no body cached, so
the CSRF constraint holds by construction). `_fan_out` now also advances a
per-key publish sequence in Redis (`agentone:sse:keyseq:<key>`, 1h TTL
refreshed per publish). Each component/fragment render records an entry —
HTML ETag, the union of `ComponentData.keys` and every key subscribed
during the render, those keys' sequences, and for *scoped* keys
(`Model:<pk>`, `Model.<fk>:<id>`, filter variants) a digest of
`(count, max pk, max updated_at)` — but only when no publish landed while
the component was building/rendering. A conditional revalidation whose
entry is still fresh (no unscoped key advanced, scoped digest unchanged)
answers `204` **before** `build()` runs; an unrelated row publishing on a
watched relation key no longer costs a rebuild. Entries live 120s and are
partitioned by user and render timezone. Any Redis/digest failure fails
open to the old render-then-compare path, which is retained. Known
contract inherited from SSE itself: the token only sees writes through the
publish path (`save()`/`atomic_update*()`) that bump `updated_at` — a raw
`QuerySet.update()` was already invisible to live tabs.

**Verification:** ✅ Confirmed — render at `components.py:375`, ETag at
`:386`, conditional 204 at `:388-390`.

#### 4b. Sidebar rows: ~400–480 queries per render

**Problem**

The chat sidebar renders up to 80 session rows (`SIDEBAR_LIMIT = 80`,
`webui/features/chats/sidebar.py:17`), and each row is its own component,
`_build_chat_sidebar_session`
(`webui/features/chats/components.py:292-369`). Per row that builder runs:

- a session fetch with a turn-count annotation (`:309-318`),
- 1–2 `exists()` probes for the streaming flag (`:325-327`),
- 1 `exists()` for the needs-approval flag (`:328-332`),
- a child-session listing (`:337`, via `sidebar.py:130-147`), and
- **`list(Project.objects.order_by("name"))` — every project, per row**
  (`:346`).

That is ~5 queries × ~80 rows ≈ 400–480 queries for one sidebar render,
mostly repeated identically across rows.

Separately, the root list itself has no SQL limit: `SessionObservables.root`
(`runtime/observable_queries/sessions/session.py:23-52`) loads all matching
sessions, and `build_sidebar_context` slices `[:SIDEBAR_LIMIT]` in Python
afterwards (`webui/features/chats/sidebar.py:161`). `sidebar_sessions()`
(`sidebar.py:46-62`) shows the limit can be pushed into SQL — it already
does `[:limit]` there.

**Proposed fix**

- Push the `LIMIT` into the SQL in `root()` (or pass it through).
- Compute the streaming and approval flags for **all** rows in two grouped
  queries, instead of per-row `exists()` probes.
- Fetch the project list **once** in the frame and pass it down to each row
  component, instead of re-listing all projects per row.

**Verification:** ✅ Confirmed — per-row builder, project re-listing, and
the unbounded `root()` + Python slice all read directly from the cited
lines.

#### 4c. Thread renders its rows twice, and loads every message pk to show 120

**Problem**

Three separate inefficiencies in thread rendering
(`webui/features/chats/parts/thread.py`):

1. **Double build.** `_build_rows` (`:717-731`) carefully prefetches
   messages, parts, and tool calls, then builds full `Row` objects
   (including per-row `_fork_anchor_fields`, `_report_session_fields`, and
   `_final_result_delivery`). But the template
   (`webui/templates/chats/parts/thread_rows.html:2-10`) emits a
   `chat-message` / `chat-query` / `chat-response` component per row
   passing only `row.obj.pk`. When inlined, each child component re-runs
   its own builder and re-queries from scratch
   (`_build_chat_message`, `webui/features/chats/components.py:161-193`).
   The prefetched `Row`s are built and then thrown away except for their
   pks and ordering.
2. **Load-everything ordering.** `_chain_ordered_pks` (`:644-685`) loads
   the pk + `prev_message_id` of **every** message in the session, sorts
   them topologically in Python, and `build_thread` then keeps only the
   last `limit` (`:812`; `DEFAULT_LIMIT = 120`, `thread.py:54`).
   A 10k-message session pays a 10k-row load to display the tail.
3. **Per-node subcall counting.** `_tool_entry_for_call` (`:371-416`)
   calls `_subcall_counts` → `call.count_subcalls(max_nodes=500)`
   (`webui/features/chats/parts/calls.py:1054-1069`), which is a BFS doing
   one query per tree node (`agent_task_call.py:683-731`). It runs again
   inside `build_subcall_flow` when the card expands — although
   `build_subcall_flow` already has a batched alternative, `_fetch_graph`
   (`calls.py:1130-1172`), which fetches a whole subtree in a few level-wise
   queries.

**Proposed fix**

- Pass the already-built `Row`s through when inlining child components,
  instead of re-querying per row. Keep the placeholder (non-inline) path
  as the re-querying one — it is a single row, not a full thread.
- Stop loading every pk: walk `prev_message` backwards from the latest
  message and stop once `limit` rows are collected — or, more robustly,
  store a per-session sequence number at insert time and page on that.
- Reuse the batched `_fetch_graph` for subcall counts, so a tool card's
  counts and its expanded flow come from one batched fetch.

**Status:** Landed 2026-12-15, all three parts (with one deviation):
1. *Rows passed through.* `thread_rows.html` now emits
   `{% component ... _row=row _session=session %}`; `_row`/`_session` are
   internal params (filtered from URLs/ids in `_clean_params`) that the
   `chat-message`/`chat-query`/`chat-response` builders consume when
   inlined — no per-row re-query, same keys/immutable/live derivation.
   Placeholder (standalone component URL) renders ignore them and load by
   pk as before.
2. *Bounded ordering* (`webui/features/chats/parts/thread_ordering.py`).
   For sessions over 256 messages (and over 2× the requested limit),
   `build_thread`/`build_thread_older` walk `prev_message` backwards from
   the unique chain tail (iterative pk lookups, bounded by the window)
   instead of loading every pk. The walk is verified before use — exactly
   one tail, no branching inside the window, no cycles, root-reached
   totals — and anything irregular (multi-tail/forked sessions, splices
   crossing the window, missing anchor on a disconnected chain) falls
   back to the existing full topological ordering. `around_pk` windows
   (merged or disjoint tail+anchor) follow the old index arithmetic via
   distance-from-tail. A recursive-CTE version was tried first and
   dropped: MariaDB rejects recursive CTEs over `server_message` here
   (error 1932), even in trivial forms.
3. *Batched subcall counting — deviation:* counts are **not** derived from
   `_fetch_graph` (it stops at session boundaries and caps at 400 nodes,
   which would change counts for delegated/cross-session subtrees).
   Instead `AgentTaskCall.count_subcalls` itself is now level-wise: one
   `values_list(pk, status)` query per depth level for the whole frontier,
   same depth/node/executing caps and `truncated` meaning. Both the
   collapsed chip (`_tool_entry_for_call`) and `build_subcall_flow`'s
   counts now cost O(depth) queries instead of O(nodes).

**Verification:** ✅ Confirmed — template component refs, the re-querying
child builders, `_chain_ordered_pks` loading all pairs at `:654`, the
`[-limit:]` slice at `:812`, and the BFS-vs-`_fetch_graph` split all read
directly from the cited code.

#### 4d. Header token aggregates: full-history `Sum()` per render

**Problem**

`Session.context_usage()` (`runtime/session/session.py:2027-2065`) computes
session token totals with a `Sum()` over **all** `SUCCESS` responses in the
session (`:2053-2065`, four token columns in one aggregate). That is one
aggregate over the session's entire response history, recomputed on every
call — and it is called from multiple places that render together on a
chat page: the header (`webui/features/chats/views.py:317-322` →
`usage_summary`, `session_ui.py:64-66`) and the right-bar panel
(`views.py:492`), plus the idle-compaction tick
(`server/tasks/tick_scheduler.py:1661`). The original audit counted three
computations per page render; at minimum the header and panel each compute
it independently.

**Proposed fix**

Cache the totals keyed by `(session_pk, max Response id)`: the sums can
only change when a new response lands, so the max response id is a correct
invalidation key. Compute once per page render and share between header
and panel.

**Verification:** ⚠️ Aggregate and call sites confirmed. The exact
"3× per page" count from the original audit was not independently
re-derived — header + panel are two separate computations today, which is
enough to justify the fix.

---

### 5. Persist rendered markdown HTML on terminal save

**Problem**

`render_markdown` (`webui/core/markdown.py:54-67`) is LRU-cached at 1024
entries, per process. That does not help much in practice:

- During streaming, every chunk is new text, so the cache misses by
  construction and markdown is re-derived per SSE tick anyway.
- On a thread rebuild, each message/response row re-derives its
  `body_html` (`thread.py:633` for messages, `:789` for standalone
  responses; `components.py:233` for the response component) — from cache
  only if that worker happened to render the identical text before.
- `body_html` is not a model field: it is a transient attribute on the
  thread `Row` dataclass (`thread.py:63`). Nothing persists it, and
  inlined rows therefore never benefit from the browser's immutable
  component caching the way finished-message components do.

**Proposed fix**

- Persist the rendered HTML on `MessagePart` / `Response` when the part or
  response reaches terminal status. Invalidation is then free: the
  terminal write *is* the invalidation, and terminal content never changes
  afterwards.
- During streaming, throttle markdown re-rendering (render on a timer /
  on pause, not per chunk).
- Note: there is no pygments/syntax highlighting in the current renderer —
  do not add one as part of this work.

**Verification:** ✅ Confirmed — LRU(1024) at `markdown.py:54`,
`body_html` as a `Row` attribute with no corresponding field on
`MessagePart`/`Response`.

---

### 6. Blocking `get_result()` polls park Celery workers

**Problem**

`AgentTaskCall.get_result` (`server/models/tasks/agent_task_call.py:461-495`)
and `AgentTaskRun.get_result` (`agent_task_run.py:660-751`) block the
calling worker in a `while True` + `time.sleep(1)` loop until the
call/run reaches a terminal status. A caller that passes a real timeout
(or `None`) parks its prefork worker for the whole sub-call duration.
Under parallel load, enough parked workers starve the tick scheduler and
ordinary task dispatch — this is the classic self-inflicted saturation
loop: the more tasks wait on sub-tasks, the fewer workers remain to run
them.

**⚠️ Correction to the original text:** the original said the loops do
`refresh_from_db()` + `sleep(1)`. The current code does **not** refresh —
both loops check the in-memory `self.status` (`agent_task_call.py:480`,
`agent_task_run.py:735`) and sleep. There is no `refresh_from_db` anywhere
in `server/models/tasks/`. Two consequences worth knowing before fixing:

- A blocking poll on a stale instance may never observe the terminal
  status at all (it only works if something in the same process mutates
  that instance) — so any fix that keeps polling must add the refresh.
- Most callers pass `timeout=0`, which returns/raises immediately without
  sleeping; the parking only happens for genuine blocking waits
  (`timeout > 0` or `None`), e.g. recursive resolution. Scope the fix to
  those callers.

Also unverified: the original's "prefetch=1" claim. No prefetch setting
exists in `config/` or `server/management/` — check the worker launch
command before assuming how many tasks one parked worker blocks.

**Proposed fix**

- *Short term:* where polling must stay, poll every 2–3s with jitter, and
  add the missing `refresh_from_db()` so the loop can actually observe
  completion.
- *Proper fix:* replace the parked worker with an async continuation —
  resume the waiting task when the call-ended observable event fires,
  instead of holding a worker. This also removes the refresh problem
  entirely.

**Verification:** ⚠️ Blocking-sleep shape confirmed; `refresh_from_db()`
and prefetch claims from the original are **not** present in the current
code/config (see above).

---

### 7. Table retention / archival

**Problem**

The large history tables grow without bound: at investigation time
`querymessagepart` ~19M rows, `querymessage` ~10.6M, `agenttaskrun` ~4M,
`agenttaskcall` ~2.8M, `genericcontent` ~1.1M (dated live snapshot — see
the header). Every remaining scan-based cost in this backlog degrades
monthly as these grow.

Two specific cleanups were found missing:

- **`GenericContent` expiry cleanup does not appear to run.** Rows carry
  `expires_at` and `extend_expired_at()` pushes it out — but a code search
  finds no job that deletes rows whose expiry has passed. The table only
  grows.
- **`SettingsModel` (~142k rows at investigation time)** is
  version-appended: every settings change mints a new snapshot row. A
  search found no unscoped `SettingsModel.objects.all()` listing in the
  codebase (only pk-scoped fetches and creates in tests) — but that
  warrants a deliberate confirmation, since one unscoped list would scan
  the whole table.

**Proposed fix**

- Add a retention job that archives (or deletes) terminal `Query*` /
  `AgentTaskRun` history beyond a retention window — or partition the big
  tables by month. Do this **after** the index/query fixes above land, so
  the retention queries themselves are index-bounded.
- Verify/implement the `GenericContent` expiry sweep and confirm it runs
  on a schedule.
- Confirm nothing lists `SettingsModel` unscoped; if the 142k-row table is
  pure append-only history, consider the same archival treatment.

**Verification:** ⚠️ Partially confirmed. Absence of an expiry-deletion job
and of unscoped `SettingsModel` listings was established by code search
for `expires_at` handling and `SettingsModel.objects` usage. The row
counts are the original live-DB snapshot and were not re-measured.

---

### 8. Unify the parallel census on actual ACTIVE queries (behaviour change)

**Problem**

There are two different "how many LLM calls are running in parallel"
censuses, and they count different things:

- **Provider/model caps** (`ApiProvider.active_call_count`,
  `api_provider.py:139-141`; `AiModelOffering.active_call_count`,
  `ai_model_offering.py:373-375`) count ACTIVE **task runs** via
  `AgentTaskRun.census_active_count` — runs stamped at creation with their
  session's resolved offering/provider (`agent_task_run.py:83-142`). This
  includes non-LLM runs that merely belong to a session resolved to that
  offering, and it needs the stamp-maintenance machinery (including the
  legacy-row backfill loop in `census_active_count`).
- **Per-key caps** count ACTIVE **`Query`** rows stamped to that key
  (`ApiKey.active_call_count`, `api_key.py:279`).

So the same admission decision can be capped by two censuses that
disagree about what is running. The run-based census is also one more
thing to keep consistent forever.

Note that `Query` currently has **no offering/model field at all**
(`server/models/queries/query.py:87-103` — `apikey`, `session`,
`session_version`, `status`, `tokens`): the offering exists only on the
session route and on `Response`. The per-key census works today only
because `call_llm` stamps `apikey` onto the query when it claims it ACTIVE
(`.agentone/scripts/core/call_llm.py:642-653`, via `atomic_update_by_pk`).

**Proposed fix**

- Stamp the offering on `Query` at the same place `call_llm` stamps
  `apikey` when claiming the query ACTIVE (new nullable FK + migration;
  backfill not required for a census).
- Count `Query(status=ACTIVE, aimodel=<offering>)` — via the new stamp —
  for the provider/model censuses too, and retire the run-stamp census.
  This is semantically what a parallel-LLM cap means: queries actually in
  flight to that offering, not runs that happen to share its session.
- This is a deliberate behaviour change, not a refactor: caps will bind
  differently (non-LLM runs stop counting). Land it with explicit tests.
  Affected coverage includes `server/tests/test_rate_limit_gates.py`
  (provider/key census semantics, header at `:9-10`) and
  `server/tests/test_admission_census.py` (the run-stamp census this
  would replace).

**Verification:** ✅ Confirmed — both census implementations, the missing
offering field on `Query`, and the `apikey` stamp site all read directly
from the cited lines.

---

### 9. Assorted small wins

#### 9a. `UserSettings()` re-parses YAML on every page

**Problem**

`UserSettings.__init__` parses two YAML files every time it is
instantiated: the defaults file (`runtime/settings/settings.py:61-69`)
and `~/.agentone/config.yaml` (`:200-208`). The layout helpers instantiate
it per page render — `appearance()` (`webui/core/layout.py:89-98`) and
`panel_open_default()` (`:108-112`).

This bypasses an existing cache: `get_config()` (`settings.py:116-139`)
caches the user config for 30s, invalidated by both TTL and file mtime.

**Proposed fix**

Read appearance values via `get_config()["appearance"]` in the layout
helpers, falling back to the defaults in code.

One caveat the original glossed over: `get_config()` returns the *user*
file's contents only — it is not merged with the defaults file the way
`UserSettings` merges it. The fallback/default handling must be replicated
at the call site, or `get_config()` taught to merge.

**Verification:** ✅ Confirmed (two parses per instantiation; 30s-TTL
`get_config()` cache exists and is bypassed).

#### 9b. `{% static_v %}` does a finder lookup + `stat` per asset per page

**Problem**

The `static_v` template tag (`webui/templatetags/webui.py:45-58`) runs
`finders.find(path)` and `os.path.getmtime()` on every call — the original
audit counted 11 calls per page. Asset paths and mtimes do not change at
runtime, so this is pure repeated filesystem work.

**Proposed fix**

`lru_cache` the tag's result per path (invalidated naturally by process
restart / deploy), or switch to manifest-based static storage
(`ManifestStaticFilesStorage`), which bakes the versioned name in at
collectstatic time.

**Verification:** ✅ Finder + stat per call confirmed at the cited lines.
The "11×/page" figure is from the original audit and was not re-counted.

#### 9c. Dashboard counts are uncached

**Problem**

The dashboard view runs 5 uncached `count()` queries per render
(chats, agents, projects, open work, active cron —
`webui/features/dashboard/views.py:29-40`), on top of its other listing
queries. The insights dashboard already solves this exact problem with a
30s cache pattern.

**Proposed fix**

Reuse the insights dashboard's 30s cache pattern for these counts.

**Verification:** ⚠️ Confirmed with correction — **5** counts, not the
6 stated originally.

#### 9d. Template compilation is *not* a problem — don't chase it

**Problem**

None, currently — included so nobody "fixes" it. With `DEBUG=False`
Django uses the cached template loader, so template *compilation* is not
a hotspot; template *execution* and context-building are (items 4b–4d).

**Proposed fix**

None. Corollary: do not set `DEBUG=True` in `settings_local.py` on the
loaded instance — it disables the cached loader and reintroduces
per-render compilation.

**Verification:** ⚠️ Architectural note, not re-measured. The
cached-loader behaviour under `DEBUG=False` is standard Django; no
`DEBUG=True` override was found in the repo's tracked settings.

#### 9e. Celery concurrency (32) vs real task load (10–20)

**Problem**

`AGENTONE_CELERY_CONCURRENCY` defaults to 32 prefork workers
(`config/settings.py:229`) against a real load of ~10–20 parallel tasks.
Surplus workers are not free: each is a potential parked poller (item 6)
and a MariaDB connection competing for the same cores.

**Proposed fix**

Set `AGENTONE_CELERY_CONCURRENCY` to roughly (expected parallel tasks +
headroom) on the loaded instance. Revisit after item 6 lands — with async
continuations instead of parked pollers, the right number changes again.

**Verification:** ✅ Default of 32 and the env override confirmed at
`config/settings.py:229` (also documented in
`config/settings_local.example.py:93`).

---

## Already cached — don't redo

At investigation time these were already in place; listed so they are not
re-proposed:

- Markdown LRU cache (1024 entries) — `webui/core/markdown.py:54`
  (see item 5 for why this is not enough on its own).
- Immutable HTTP caching for finished messages / terminal responses
  (`private, max-age=31536000, immutable` in
  `webui/core/components.py:381-382`).
- Redis-backed Django cache wiring.
- Config 30s TTL cache — `get_config()`, `runtime/settings/settings.py:116-139`
  (see item 9a for the one caller still bypassing it).
- Scheduler session-folder sweep throttle (600s).
