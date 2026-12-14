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
land). Items are ranked roughly by (impact × frequency) / effort. Item
numbers are stable identifiers — landed items are removed, leaving gaps
(there is currently no item 3).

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

Terminal `AgentTaskCall` / `AgentTaskRun` payloads (status `ENDED` /
terminal run status) are immutable once ended, yet every lookup is a DB
round-trip — the same hot-path pattern the landed parts of this item
removed for the other immutable families (`GenericContent` in
`server/models/content.py`; the version models and `SettingsModel`
snapshots in `server/models/immutable_cache.py`, both landed 2026-12-15).

**Proposed fix**

- Add a per-PK `lru_cache` (per worker process) or a Redis cache with no
  expiry for terminal call/run payloads, following the
  `immutable_cache.py` pattern (populate when a call/run reaches
  terminal status, evict only on delete).
- No other invalidation is needed — terminal rows never change, so a
  cached value can never go stale.

**Verification:** ✅ Confirmed (original audit, 2026-12-14).

---

### 4. Sidebar rows: ~400–480 queries per render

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
a hotspot; template *execution* and context-building are (item 4).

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
