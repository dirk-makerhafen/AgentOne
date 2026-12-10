# Observables — write-side keys, read-side API, per-tab events

> **Status: implemented.** Every ORM row publishes an explicit list of keys;
> every connected browser tab subscribes to exactly the views it rendered, and
> the subscription is registered **before** the read that produced it. Redis
> fans an event out only to the tabs that registered that key. There is no
> broadcast, no callback registry, no client-side invalidation logic, and no
> DOM-scanning watch POST.

The legacy pyHtmlGui app (`ui/`) is gone; `webui/` is the only UI. See
[`ui-rewrite.md`](ui-rewrite.md) for the rendering/component side and
[`ui-implementation-guide.md`](ui-implementation-guide.md) for the normative
rules and agent checklist.

## Stages

| Stage | File | Mechanism |
|---|---|---|
| Publish | `server/models/observables.py` | `ObservableMixin.save()` / `delete()` / `atomic_update()` / `atomic_update_by_pk()` call `notify_observers()`, which calls `publish_model_event(keys, instance, action)`. The event is deferred with `transaction.on_commit`, so a component can never refetch a pre-commit row. |
| Keys | each model's `observable_keys(previous)` | One explicit method per model, written next to its fields. `runtime/observable_keys.py` holds only the grammar (`row_key`, `relation_key`, `root_key`, `val`) and transition helpers (`values_for`, `id_values`, `previous_value`). No dispatch table, no field introspection. |
| Fan-out | `server/models/observables.py` | `_fan_out()` increments a global sequence, looks up `agentone:sse:keys:<key>` → client ids, drops dead clients, and `PUBLISH`es one JSON message per tab channel. |
| Transport | `webui/core/events.py` | `/app/ws/events/?client=<id>` forwards only that tab's events. When a stream connects it compares the global publish sequence with the one recorded by the page render; if anything was published in the gap it sends `reset` so every live component refetches. |
| Subscribe | `runtime/observable_queries/observer.py` + `webui/core/components.py` | A page render starts a generation; every read through `runtime/observable_queries` registers its keys *before* the query runs, and every component/fragment registers its `ComponentData.keys` before the response is sent. |

## Key grammar

```
Model:<pk>                    one row
Model.<relation>:<id>         a foreign-key scoped list
Model.root                    rows with no parent_*
<key>@<field>:<value>         an explicit filter variant
```

`@` separates filter suffixes from the base key. Keys never contain `[`, `,`
or whitespace, because htmx tokenises `hx-trigger` on those and the key is used
verbatim as an event name.

Every publisher also emits the **bare model key** (`Message`, `SessionModel`,
…). That is the subscription for lists that only ever show "all rows of this
model"; it removes the need for a generic "any key" filter.

Examples:

| Write | Keys |
|---|---|
| `Message` in session 7 | `Message`, `Message:42`, `Message.session:7`, `Message.session_version:3` |
| Root `SessionModel` archived | `SessionModel`, `SessionModel:7`, `SessionModel.root@is_archived:true`, `SessionModel.root@is_archived:false`, `SessionModel@is_active:true` |
| `WorkItem` moved to `done` | `WorkItem`, `WorkItem:9`, `WorkItem.project:4@terminal:true`, `WorkItem.project:4@terminal:false`, … |

### Both old and new values

A row that leaves a list must invalidate that list too, so transitions publish
both sides:

```python
session.is_archived = True
session.save()   # previous={"is_archived": False}
```

emits `SessionModel.root@is_archived:true` **and**
`…@is_archived:false`. `previous` is the dirty-field map from
`ObservableMixin.save()` (changed fields only); `atomic_update_by_pk()` reads
the previous values from the database. `previous_value()` falls back to the
current value for unchanged fields, so an unrelated save publishes only the
current side.

`runtime/observable_keys.py` never inspects the model. Each model declares its
own policy, e.g.:

```python
def observable_keys(self, previous=None):
    keys = [row_key(self, self.pk)]
    archived = values_for(self.is_archived, previous, "is_archived")
    for value in id_values(self, previous, "parent_project"):
        base = relation_key(self, "parent_project", value)
        keys.append(base)
        keys.extend(f"{base}@is_archived:{val(flag)}" for flag in archived)
    if self.parent_project_id is None:
        keys.extend(f"{root_key(self)}@is_archived:{val(flag)}" for flag in archived)
    return keys
```

Models that say nothing inherit a row-only default from `ObservableMixin`
(`Model` + `Model:<pk>`).

## Read side

`runtime/observable_queries/` is the only place a view may obtain live data.
Each method returns an `ObservableList` (evaluated rows **and** the keys that
invalidate them) or an `ObservableValue`:

```python
@dataclass(frozen=True)
class ObservableList:
    model: type[Model]
    rows: tuple[Model, ...]
    keys: tuple[str, ...]
```

There is no public `QuerySet`: the filter and the key are written on adjacent
lines, so they cannot drift apart. Adding a new live list is a two-line change.

**Observe-before-read.** Keys are a pure function of a method's arguments, and
querysets are lazy, so `ObservableBase._list()` subscribes the active tab
*before* `tuple(queryset)` runs:

```python
def _list(self, queryset, *keys):
    subscribe(keys)                       # SADD reverse index + watch hash
    return ObservableList(queryset.model, tuple(queryset), tuple(keys))
```

A write that commits between the read and the browser receiving the event is
therefore impossible to miss. Builders that still hand-roll a query call
`subscribe(keys)` explicitly before it (e.g. the chat thread, tool cards,
sidebar rows).

| Module | API |
|---|---|
| `sessions.py` | `root(archived=, project_id=, search=)`, `children()`, `by_project()`, `by_pk()`, `by_agent(agent_name, workspace_id=, project_id=, exclude_types=, limit=)`, `active_subagent_count()` |
| `conversation.py` | `Message/Query/Response/TaskCall`: `by_session()`, `by_pk()`, `Response.by_query()`; `TaskCall.parked()`, `running(session_ids)`, `stopped_for_approval(session_ids)` |
| `agents.py` | `AgentModel`/`SkillModel`: `root()`, `by_parent_project()`, `by_parent_agent()`, `by_parent_skill()`, `by_pk()`; version lists `by_agent()` / `by_skill()` |
| `structure.py` | `Project.root()`/`by_pk()`, `WorkspaceModel.all()`/`root()`/`by_project()`/`by_pk()`, `ApiProvider.root()`, `AiModel.by_pk()`/`by_provider()`, `TerminalSession.by_pk()`/`by_session()` |
| `work.py` | `Cronjob`/`DataCollection`/`WorkItem` root and relation lists (+ `by_pk()`), `CollectionItem.by_collection()` |
| `base.RowObservables` | `by_pk()` fallback for models the UI observes by primary key only |

A coverage test asserts that every model needing relation/filter keys declares
its own `observable_keys()`; everything else inherits the row-only default, so
adding a model without deciding how the UI observes it fails CI.

A second test asserts the cross-side invariant: for a row in the state a list
filters on, **every key the list subscribes to is a key the writer publishes**
(`test_observable_queries.py`). Because both sides build keys through the same
helpers, this is structural rather than hopeful.

## UI status

The section sidebars (agents, projects, workspaces, skills, cron, collections,
work items, chats/dashboard), the chat row cards (query, response, message,
tool summary/subcalls), the chat status cards, the work-items kanban board, the
dashboard activity rows and the assistant history panels all read through this
API and take their keys from the returned `ObservableList`/`ObservableValue`.

Two reads intentionally stay hand-rolled because the API cannot express them
without becoming a rendering concern:

* `webui/features/chats/parts/thread.py:build_thread()` — the last-N-turns
  window with `prev_message` chain ordering and `?around=` anchoring. It
  subscribes `Message.session`, `Query.session`, `Response.session` and the
  session row key before reading.
* `webui/features/chats/views.py:_panel_context()` / `composer_state()` — the
  right-bar tab payloads and composer options. Their fragments are small,
  pk-scoped and register their keys in the view.
* `webui/features/chats/components.py:_build_chat_sidebar_session()` — one
  sidebar row combines "is streaming", "needs approval", visible child ids and
  the project selector in a single per-row query set; its keys are registered
  before those reads.

## Redis layout

```
agentone:sse:watch:<client>   ZSET    key -> page generation   (TTL 60, heartbeat)
agentone:sse:keys:<key>       SET     client ids               (TTL 300)
agentone:sse:gen:<client>     STRING  current page generation
agentone:sse:seq              STRING  global publish sequence
agentone:sse:seq:<client>     STRING  sequence the page was rendered at
agentone:sse:<client>         CHANNEL one per connected tab
```

* `begin_generation(client)`: increments the generation and removes every key
  from the previous generation (reverse index included), so navigating away
  cannot leave the tab subscribed to the old page.
* `register_keys(client, generation, keys)`: `ZADD watch`, `SADD` reverse index,
  refresh TTLs. A registration from an older generation is ignored (a late
  request from the page the tab already left).
* `note_render(client)`: records the global publish sequence at page render.
* `take_missed(client)`: called when the event socket connects; compares the
  global sequence with the recorded one and returns True when a write happened
  in between (the stream then sends `reset`).
* The heartbeat calls `touch_client()` every 15 s.
* A hard-killed tab expires after `WATCH_TTL`; the next fan-out prunes its
  reverse-index entries (`SREM`) instead of publishing into the void.
* `reset_client()` removes the tab when its stream ends cleanly.

The stream carries **event names**, never HTML. A lost event costs exactly one
refetch, and `reset` is sent whenever the sequence shows a possible gap, so a
tab recovers without a reload.

## Browser side

`webui/static/webui/app.js` (with the WebSocket shim in
`webui/static/webui/ws-events.js` and the event socket consumer in
`webui/core/events.py`):

1. The **page render** generates the client id (`data-client-id` on `<body>`),
   starts a generation and registers the keys of every inline component before
   sending the document. Duplicated tabs get distinct ids (the id is not stored
   in `sessionStorage`).
2. Every htmx request sends `X-AgentOne-Client` and `X-AgentOne-Gen`; a
   middleware activates that observer for the request. A page render (boosted
   navigation included) bumps the generation and returns it in
   `X-AgentOne-Gen`; `app.js` stores the latest value for later requests.
3. Components/fragments register their `ComponentData.keys` server-side before
   the response is sent, so the DOM never has to be scanned for `sse:`
   triggers. `POST /app/sse/watch` no longer exists.
4. ETag revalidation is unchanged: `data-component-etag` / the path cache make
   an unchanged refetch answer `204` and htmx keep focus, scroll and open
   `<details>`.
5. `reset` refetches every live component. It is sent on reconnect and
   whenever the publish sequence shows a write during the render→connect gap;
   it is not needed on a quiet first load.

## Tests

| File | What it pins |
|---|---|
| `server/tests/test_observables.py` | every model's key policy, bare keys, old+new transitions, `on_commit`, generation registration/pruning, `take_missed`, fan-out isolation, dead-client pruning, `save/delete/atomic_update/publish_by_pk` |
| `server/tests/test_observable_queries.py` | registry coverage, no queryset escape, every read key is published by the writer, **subscribe happens before the query** |
| `server/tests/test_events.py` | frame format, event-name parsing, client-id validation, socket close codes |
| `server/tests/test_webui_components.py` | ETag/204, cache headers, immutable components, `render=full` vs `render=htmx`, preserved wrappers, **page/component renders register their keys** |
| `webui/tests.py` | full page/boosted shell contracts, fragment routes, chat rendering |

## Known limitations

- `publish_model_event` is synchronous per publish (one `SMEMBERS` per key,
  pipelined). Bursts of hundreds of keys would benefit from a single
  Lua/pipeline lookup; the current volume (a handful of keys per write) does
  not justify it.
- An immutable component (finished message, terminal response) is rendered
  once with `max-age=31536000, immutable` **only when its whole session is
  inactive**. A message inside an active session stays `no-cache` so an edit
  or a late part still shows up.
- A component that hand-rolls its query and registers *after* the read has a
  window of milliseconds; `take_missed` covers it at the socket level, and the
  hot paths (`observable_queries`, chat thread/message/tool cards) register
  before reading.

## File index

- `runtime/observable_keys.py` — grammar helpers, `partial_row_keys`,
  `observable_keys()` wrapper
- per-model `observable_keys()` — the invalidation policy, next to the fields
- `runtime/observable_queries/` — `base.py`, `observer.py`, `sessions.py`,
  `conversation.py`, `agents.py`, `structure.py`, `work.py`
- `server/models/observables.py` — `ObservableMixin`, subscription registry,
  `publish_model_event`, `_fan_out`
- `server/models/base_model.py` — `BaseModel(ObservableMixin, DirtyFieldsMixin)`
- `webui/core/events.py` — event socket (+ HTTP SSE fallback)
- `webui/core/components.py` — component registry, ETag/cache policy, key
  registration
- `webui/middleware.py` — activates the request's observer from the headers
- `webui/static/webui/app.js` — client id/generation headers, ETag handling
