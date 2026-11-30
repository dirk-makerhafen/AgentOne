# Subagent delivery redesign

Status: design decision recorded 2026-11-29; implemented 2026-11-30. This document records the delivered subagent/tool-surface contract.

## Invariant

> **One delegation → one handle → one durable delivery → one explicit claim.**

A delegated result is created once, identified by a `delivery_id`, and delivered at most once into the parent's context. Waiting claims that delivery; waiting never creates a second delivery channel.

No new database table is needed. Existing rows carry the state:

- `subagent_id` = child `SessionModel.pk`.
- `delivery_id` = the pk of the `AgentTaskCall` created by `child_session.add_user_message(...)` inside `spawn_subtask` (currently the `taskcall` passed to `ingest_subagent_result` as `result`).
- “already delivered” = a parent `Message` with `message_type=SUBAGENT_RESULT` whose part `template_data` records that `delivery_id`.

## Why this is needed

Four combinations of non-blocking delegation, wake-on-arrival behavior, and `await_subsession` were audited:

| # | Combination | Verdict |
|---|---|---|
| 1 | `immediate` + non-blocking + `await_subsession` | Real bug: result appears in the current turn's tool output **and** again in a later parent turn. |
| 2 | `immediate` + non-blocking, no `await_subsession` | Can happen, but not inherently a duplicate. Timing is nondeterministic; under `schedulerStrategy: queue` the delivery can self-park. |
| 3 | `passive` + non-blocking + `await_subsession` | Real bug: duplicate in context, even though current docs prescribe this combination. |
| 4 | `passive` + non-blocking, no `await_subsession` | Intended behavior: persisted for the next turn, no wake-up. |

Root causes in the audited implementation:

- `spawn_subtask(blocking=False)` schedules a separate `ingest_subagent_result` call.
- `await_subsession` waits on the child's newest `ingest_user_message` call, not on a durable result object; repeated calls can return the same result with no consumption marker.
- `ingest_subagent_result` calls `add_user_message(execute_turn=...)` as a normal task call. Under `schedulerStrategy: queue`, `add_user_message(execute_turn=True)` parks at `WAITING_QUEUE` when `_has_active_call()` is true — and that set includes the calling call itself.
- `ingest_subagent_result` returns the parked `AgentTaskCall`, so its own run waits for that call; `_session_queue_blocked()` can then see the wait as live work and refuse to release it.
- Per-TI drain can release parked ingest calls without the session FIFO gate; the tick/recovery gate refuses. The recovery beat entry is currently commented out in `config/settings.py`.
- Result extraction is effectively “newest child message,” which can be intermediate narration, steered output, or a plan-only text message.

Relevant files:

- `.agentone/scripts/subagents/spawn_subtask.py`
- `.agentone/scripts/subagents/await_subsession.py`
- `.agentone/scripts/subagents/ingest_subagent_result.py`
- `.agentone/scripts/subagents/message_subsession.py`
- `.agentone/scripts/subagents/start_subsession.py`
- `.agentone/scripts/subagents/list_subsessions.py`
- `.agentone/scripts/core/ingest_user_message.py`
- `.agentone/scripts/core/final_result.py`
- `runtime/session/session.py`
- `runtime/tasks/call_scheduler.py`
- `runtime/tasks/run_scheduler.py`
- `runtime/tasks/call_fsm.py`
- `server/tasks/tick_scheduler.py`
- `server/models/enums/message_enums.py`
- `docs/core-mechanisms.md` (stale descriptions)
- `server/tests/test_subagent_result.py` (regression coverage for all four scenarios)

## Tool surface

No 4-value `mode` enum. Use one default path plus two explicit escape hatches:

```python
spawn_subtask(
    prompt: str,
    start_turn: bool = True,
) -> {
    "subagent_id": int,      # child SessionModel.pk
    "delivery_id": int,      # child initial add_user_message AgentTaskCall.pk
    "status": "running",
}
```

```python
await_subtask(
    subagent_id: int | None = None,
    delivery_id: int | None = None,
    sessionname: str | None = None,
) -> {
    "subagent_id": int,
    "delivery_id": int,
    "result": ingest_call,  # framework auto-awaited
}
# auto-awaited payload: {"delivery_id", "status", "result"}
```

```python
subagents(
    action: "list" | "get" | "send" | "stop",
    ...
)
```

`final_result` stays as the explicit end-of-turn tool and becomes the authoritative child result payload.

### Parameter name: `start_turn`

`wake` was rejected as too implementation-flavored and ambiguous. `start_turn` says what actually happens:

- `start_turn=True` (default): insert the `subagent_result` message and start a new parent turn when the child result arrives.
- `start_turn=False`: insert the `subagent_result` message without starting a turn; it becomes visible on the parent's next turn.

Internally, admission updates the marker in place; `start_turn=True` parks exactly one `process_turn` for the admitted message. No `add_user_message` call is made from inside the ingest task, which avoids self-parking under `schedulerStrategy: queue`.

### `spawn_subtask`

Always creates a durable delivery. The tool result is only a handle: `subagent_id`, `delivery_id`, `status`. It never contains the child's answer.

### `await_subtask`

Waits on and claims a specific delivery. It does **not** inspect “latest child message” to decide whether delivery happened; it checks for the `subagent_result` message carrying `delivery_id`.

| State when `await_subtask` is called | Behavior |
|---|---|
| child still running | wait on the child call via framework argument dependency |
| result ready, marker `pending` | claim it synchronously (`status=claimed`, hidden), then return the result as this tool's output |
| marker already `delivered` | claim it and cancel the parked wake; never insert the result body again |
| child failed/cancelled | the dependency cancels the ingest call; no fabricated result is inserted |

This replaces old `await_subsession` semantics. Calling it immediately after `spawn_subtask` gives the old `blocking=True` behavior without a separate blocking flag.

### `subagents`

One control surface for the existing `list_subsessions` / `message_subsession` / stop operations:

- `list` — include child session id, `delivery_id`, child status, whether a `subagent_result` message exists.
- `get` — full state and stored report metadata.
- `send` — follow-up/steer to a running or idle child.
- `stop` — cancel child work.

`message_subsession` only sends input to the child; result admission is handled by the delivery rail.

### `final_result`

The child's `final_result` tool result becomes the report body. If a child goes idle without calling `final_result`, emit:

```text
result_status = "partial"
result = last text, explicitly marked non-authoritative
```

Do not silently promote text-only output to a completed result.

## Old-to-new mapping

| Old surface | New equivalent |
|---|---|
| `spawn_subtask(blocking=True)` | `spawn_subtask(...)` + `await_subtask(subagent_id=...)` |
| wake-on-arrival | `spawn_subtask(...)` with default `start_turn=True` |
| next-turn delivery | `spawn_subtask(..., start_turn=False)` |
| `await_subsession` | `await_subtask` with fixed durable-delivery semantics |
| `message_subsession` | `subagents(action="send", ...)` |
| `list_subsessions` | `subagents(action="list", ...)` |
| callable `ingest_subagent_result` | framework-internal only |
| global delivery mode | retired |

Explicitly rejected: a `wait|report|queue|silent` enum, and a `silent` mode. Ignoring the handle is sufficient; one fewer concept for users and agents.

## Delivered marker: `MessageType.SUBAGENT_RESULT`

The enum now includes:

```python
SUBAGENT_RESULT = "subagent_result"
```

Use it for the parent-side message created by result delivery:

- `role = USER`
- `message_type = SUBAGENT_RESULT`
- part type `MESSAGE`, content type `TEMPLATE` or `TEXT`
- `template_data` includes at least:

```json
{
  "subagent_id": 123,
  "delivery_id": 456,
  "status": "delivered",
  "result_status": "completed"
}
```

`delivery_id` is the `AgentTaskCall.pk` created by the child's initial `add_user_message` in `spawn_subtask`. This is already the value currently passed as `result` to `ingest_subagent_result`, so it requires no new identity scheme.

The check for “was this result already added?” becomes:

```python
Message.objects.filter(
    session=parent,
    message_type=MessageType.SUBAGENT_RESULT,
    ...matches delivery_id in part.template_data...,
).exists()
```

Because `Message` has no generic metadata field, store the ids in the part `template_data` (or add a dedicated part if that proves cleaner). Match and insert inside one transaction, e.g. using `select_for_update()` on the parent `SessionModel`, so concurrent `await_subtask` and scheduled delivery cannot both insert.

This is a choices/enum change plus tool/script changes — **no new table**.

## Internal delivery rail

Delivery is framework-owned. The internal task is registered only under `tasks:`, not `tools:`, so the LLM cannot call it directly.

```text
spawn_subtask
  → fork child session
  → child_session.add_user_message(...) -> AgentTaskCall pk = delivery_id
  → create hidden SUBAGENT_RESULT marker (status=pending)
  → schedule ingest_subagent_result(result=taskcall, delivery_id, start_turn)
  → return {subagent_id, delivery_id, status}

child finishes / final_result resolves
  → ingest_subagent_result resolves the authoritative final_result body
  → under parent-row lock: marker pending -> delivered, hide_from_context=False
  → if start_turn=True: park exactly one process_turn for the marker
  → ingest call ends; session drain releases the parked turn
```

`await_subtask` uses the same marker:

```text
await_subtask(handle)
  → claim_delivery_state(delivery_id) synchronously: status=claimed, hidden
  → if already claimed: return "already claimed" (no second body)
  → if the wake is ACTIVE_RUNNING: return "already delivered in the current turn"
  → if a wake survived cancellation: return "result delivery already scheduled"
  → otherwise schedule ingest_subagent_result(claim_only=True)
  → ingest returns {delivery_id, status: completed|partial, result}
  → the framework auto-awaits that call; the body becomes this tool's output
  → cancellable wakes (WAITING_*, ACTIVE_QUEUED) are cancelled
```

If the scheduled delivery won the race while its wake is still cancellable, `await_subtask` sees the `delivered` marker, flips it to `claimed`, cancels the wake, and still returns the result in-turn. If the wake has already reached `ACTIVE_RUNNING`, the body is in context: the live turn is left running and `await_subtask` returns `result: "already delivered in the current turn"`. If cancellation loses that race and a wake is still queued, `await_subtask` returns `result: "result delivery already scheduled"` rather than emitting a duplicate; the later wake delivers the body. It never cancels an active parent call.

## Result extraction rules

The child's `final_result` tool body is authoritative, whether it is still present as a `TOOLCALL` part or has been rewritten by ingest into a `MESSAGE` part tagged `template_data={"final_result": True}`. A child that stops without calling it yields `status="partial"` and its last assistant text, explicitly marked non-authoritative. Failure/cancellation is propagated by the existing task-dependency scheduler; the ingest path never fabricates a completed result from intermediate narration.

Each continued/follow-up child round gets its own `delivery_id` (a new `ingest_user_message` taskcall in the child), so old report bodies cannot leak into later rounds.

## How the four scenarios are fixed

| Old scenario | New behavior |
|---|---|
| wake + non-blocking + `await_subtask` | The marker is claimed in-turn; the scheduled delivery sees `claimed` and parks no wake. No duplicate. |
| wake + non-blocking, no await | Default `start_turn=True` moves the marker to `delivered` and parks one parent turn. Admission never calls `add_user_message` from inside ingest, so queue mode cannot self-park. |
| next-turn + non-blocking + `await_subtask` | `start_turn=False` plus an in-turn claim; either ordering leaves one hidden marker and no wake. |
| next-turn + non-blocking, no await | Intended `start_turn=False` behavior: the visible marker is present on the parent's next turn. |

## External research that informed this

- **OpenCode**: subagent tool returns `{sessionID, status:"running"}` immediately; the child session is the running unit. `<background-result kind="subagent">` is emitted at each child idle boundary, admitted to the parent inbox with a stable notification id, then wakes the parent. In-turn continuation is tool-call-driven (`needsContinuation` comes from locally executed tool calls); no tool call ends the turn. Structured Code Mode agents have an explicit `structured_output` ends-turn tool. `steps` cap forces a text-only summary. Ctrl+B backgrounding is for shell/job calls, not subagents.
- **Hermes**: background completion is stored durably before queue admission; successful admission suppresses repeat delivery within a running gateway; crash/restart is at-least-once; control actions are `list`, `steer`, `stop`, `continue`.
- **Claude Code**: background results arrive as completion notifications marked as automated events, not user messages; orchestrator subagents wait for workers; structured handback exists in auto mode.

Sources:

- https://opencode.ai/docs/agents/
- https://opencode.ai/changelog/v2.3.0
- https://github.com/anomalyco/opencode/pull/63382
- https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation
- https://code.claude.com/docs/en/sub-agents
- https://code.claude.com/docs/en/tools-reference

## Implementation status

Shipped:

- `MessageType.SUBAGENT_RESULT` plus the choices migration.
- `runtime/subagent_delivery.py` with one transactionally guarded marker per delegation.
- `spawn_subtask`, `delegate_task`, and `message_subsession` return/record `delivery_id`.
- `await_subtask` claims a delivery in-turn; `await_subsession` remains a deprecated alias.
- `subagents(action="list" | "get" | "send" | "stop")` as the consolidated control surface.
- Framework-only `ingest_subagent_result` with authoritative `final_result` extraction and `partial` fallback.
- Removal of the old global delivery setting from settings, runtime, loader, API/UI, manifests, docs, and tests.

Explicitly rejected: a `wait|report|queue|silent` enum, and a `silent` mode. Ignoring the handle is sufficient; one fewer concept for users and agents.
