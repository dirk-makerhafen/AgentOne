# Optimisations backlog — CPU / DB load under parallel tasks

Recorded 2026-12-14 after investigating saturation under ~10-20 parallel
agent tasks (MariaDB and Daphne each pegging a core, most of the 32 Celery
prefork workers at 25-30% CPU, load avg ~19). Live evidence: 12s sampling of
MariaDB `information_schema.PROCESSLIST`, table row estimates
(`querymessagepart` ~19M, `querymessage` ~10.6M, `agenttaskrun` ~4M,
`agenttaskcall` ~2.8M, `genericcontent` ~1.1M), and code-level hot-path audit.

This file contains only open items (completed fixes are removed as they
land). Items are ranked roughly by (impact × frequency) / effort.

---

## Backlog

### 1. Tick scheduler: composite indexes

`server/tasks/tick_scheduler.py` runs 13 routines every 10s. (Lock,
watermark, throttles, `.only()` narrowing, outcome LIMIT, and the batched
release/propagate/reconcile probes are done; what remains is index support
for the tick filters, which currently rely on single-column indexes:)

- `AgentTaskCall(status_detail, dont_start_before, priority)` — release
  passes filter by status_detail + due time, ordered by priority.
- `WorkItem(status, verify_status)` — verify pass selects
  `IN_REVIEW` + `verify_status IS NULL`; outcome pass selects
  `IN_PROGRESS` + terminal root task.
- `CollectionItem(reconciled_at)` — reconcile pass scans
  `reconciled_at IS NULL` every tick (indexed only by created/score).

### 2. Immutable/version rows: permanent per-PK cache

These models raise on save-after-create and **cannot change**:
`AgentVersionModel`, `TaskDefinitionVersion`, `SkillModelVersion`,
`SessionVersionModel`, `AdhocToolVersion`, `QueryTemplateVersion`,
`SettingsModel` snapshots, and `GenericContent` by sha256 (only
`expires_at` ever moves). Today: one DB round-trip per `GenericContent` ref
per render (`content.py:247` `resolve_generic_content_refs`, recursive per
ref) and agent/task re-resolution per turn. Fix: per-PK `lru_cache` (per
worker) or Redis with no expiry; evict only on delete. Terminal
`AgentTaskCall`/`AgentTaskRun` payloads (status `ENDED`) are likewise
immutable and cacheable. Invalidation: none needed by construction.

### 3. Catalog snapshot for routing + composer (Redis, 30-60s TTL)

`build_chain` scans **all** enabled offerings and Python-scores every row
per routing decision (`runtime/routing/candidates.py:232-428`); the composer
rebuilds the picker from scratch per render — `model_groups()` +
`selectable_aimodels()` twice (`session_ui.py:338-341`,
`aimodel_picker.py:62-124`, including per-model `health_blocks_calls()`).
Fix: one cached payload (enabled offerings + providers + enabled keys with
health/budget flags) in Redis, 30-60s TTL, version-bumped on
`AiModel`/`AiModelOffering`/`ApiProvider`/`ApiKey` observable writes (publish
already fires there). Keep volatile bits (cooldowns, ACTIVE census, usage
windows) read live — those are now single indexed queries. Also dedupe the
double `selectable_aimodels()` scan in `composer_config`.

### 4. ETag-before-render (the 204 path currently saves zero CPU)

`webui/core/components.py:375,386` computes the ETag from fully rendered
HTML, so every SSE-triggered refetch pays full `build()` +
`render_to_string()` even when nothing changed; 204 saves only bytes/DOM.
Fix: cheap version token checked *before* rendering — observable publish
sequence (already in Redis) or `max(updated_at, id)` per component scope —
204 on token match; or cache rendered HTML server-side keyed
`(component, pk, params, token)`. Keep CSRF masking out of any cached body.

Related batching fixes (query elimination, no cache needed):

- **Sidebar** (`webui/features/chats/components.py:292-369`): ~80 rows ×
  ~5 queries ≈ 400-480 queries/render, including re-listing **all projects
  per row** and a root list with no SQL LIMIT (`sidebar.py:161` slices in
  Python). Push LIMIT into SQL, compute streaming/approval flags for all
  rows in 2 grouped queries, pass projects down from the frame.
- **Thread double-build** (`thread.py:717-731` bulk prefetch discarded, then
  per-row components re-query incl. `_fork_anchor_fields`,
  `_report_session_fields`, `_final_result_delivery`):
  pass built `Row`s through when inlining. `_chain_ordered_pks` loads
  **every** message pk in the session to show the last 120 — walk
  `prev_message` backwards from the latest, or store a per-session sequence
  at insert. `_tool_entry_for_call` → `count_subcalls` BFS is one query per
  node (≤500/tool card) and runs again inside `build_subcall_flow`; reuse
  the batched `_fetch_graph` (`calls.py:1130-1172`) for counts.
- **Header token aggregates** (`session.py:2053-2069`): `Sum()` over all
  session SUCCESS responses per SSE tick, computed 3× per page. Cache keyed
  `(session_pk, max Response id)`.

### 5. Persist rendered markdown HTML on terminal save

`webui/core/markdown.py` is LRU-cached (1024 entries, per-process), but
streaming guarantees misses and every thread rebuild re-derives `body_html`;
inlined rows never touch the browser's immutable cache. Fix: persist
rendered HTML on `MessagePart`/`Response` at terminal status (invalidation =
the terminal write itself); throttle markdown during streaming. (No
pygments/highlighting exists — don't add one.)

### 6. Blocking 1s polls pin prefork workers

`_await_call` (`runtime/adhoc_tools.py:891-914`) loops
`refresh_from_db()` + `sleep(1)` for the whole sub-call duration, holding a
worker (prefetch=1): 20 adhoc flows ≈ 20/32 workers parked and starving the
tick. Short-term: 2-3s poll with jitter. Proper fix: async continuation
(resume on call-ended observable event) instead of a parked worker.
`AgentTaskCall/Run.get_result` have the same shape on cached status.

### 7. Table retention / archival

`querymessagepart` ~19M rows and growing; every remaining scan-based cost
degrades monthly. Add a retention job archiving terminal `Query*` /
`AgentTaskRun` history (or partitioning by month) once the queries above are
index-bounded; verify `GenericContent` expiry cleanup actually runs.
Also: ~142k `SettingsModel` rows (version-appended snapshots) — confirm
nothing lists them unscoped.

### 8. Unify the parallel census on actual ACTIVE queries (behaviour change)

The current census counts ACTIVE *task runs* stamped with their session's
resolved offering/provider (incl. non-LLM runs), while per-key caps count
ACTIVE `Query` rows. Unifying means stamping the offering on `Query` when
`call_llm` claims it ACTIVE (`call_llm.py:633-652` already stamps `apikey`
there) and counting `Query(status=ACTIVE, aimodel=…)` everywhere —
semantically what a parallel LLM cap means, and one less census. Needs a
deliberate decision + test updates (`test_rate_limit_gates.py:433-489`
encodes the run-based census).

### 9. Assorted small wins

- `UserSettings()` re-parses 2 YAML files on **every** page
  (`webui/core/layout.py:89-98,108-113`), bypassing the existing 30s-TTL
  `get_config()` cache (`runtime/settings/settings.py:116-139`). Use
  `get_config()["appearance"]`.
- `{% static_v %}` does finder + `stat` per asset per page
  (`webui/templatetags/webui.py:45-58`, 11×/page) — `lru_cache` or manifest
  static storage.
- Dashboard counts: 6 uncached `count()`s per render
  (`webui/features/dashboard/views.py:29-39`) — reuse the insights
  dashboard's 30s cache pattern.
- Template compilation is *not* a problem (`DEBUG=False` → cached loader);
  execution/context-building is. Don't set `DEBUG=True` in
  `settings_local.py` on the loaded instance.
- Celery concurrency 32 prefork vs 10-20 real tasks: consider
  `AGENTONE_CELERY_CONCURRENCY` ≈ tasks + headroom; fewer parked pollers,
  less MariaDB connection pressure. (After item 6, revisit.)

---

*Already-cached at investigation time (don't redo): markdown LRU, finished-
message immutable HTTP caching, Redis Django cache wiring, config 30s TTL,
scheduler folder-sweep throttle (600s).*
