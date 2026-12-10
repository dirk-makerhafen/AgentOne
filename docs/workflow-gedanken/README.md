---
type: konzept
status: entwurf
updated: 2026-12-10
tags: [workflow, engine, runner, entwurf]
---

# Workflow Engine — Design and Implementation Plan

**Status:** implemented (first slice + gates); see §17
**Scope:** the runner/adapter that executes `task.md` and `workflow.md` on top of the existing AgentOne task infrastructure.
**Companion docs:** `docs/workflow-gedanken/08-task-format.md`, `docs/workflow-gedanken/09-workflow-format.md`, `docs/core-mechanisms.md`, `docs/work-items.md`.

> **Authoring docs:** use [docs/workflows/README.md](../workflows/README.md).
> This file is the design history, not the current user guide.

---

## 1. Goal

Execute the user-facing workflow layer **without building a second engine**.

The framework already has:

- `TaskDefinition` / `TaskDefinitionVersion` — versioned, scoped definitions.
- `TaskInstance` — binds a definition version to a session.
- `AgentTaskCall` — a logical invocation and dependency promise.
- `AgentTaskRun` — one execution attempt with retries, rate limits, cancellation.
- `map` — runtime fan-out.
- `ask_user` / `HALTED_APPROVAL` — human decisions.
- The ATC tree — run history and observability.

The workflow layer adds:

- Markdown/YAML definition parsing and validation.
- Reference resolution and typed inputs/outputs.
- A **runtime compiler** that turns a workflow graph into ATCs.
- Thin adapters for `prompt`, `agent`, and `script`.
- `ENDED_SKIPPED` and skip propagation.
- A direct invocation facade (`invoke_task`) that does not depend on agent allowlists.

No new scheduler, no new retry loop, no new run database.

---

## 2. Core design rule

> **Definitions are static → `TaskDefinitionVersion`.
> Execution is dynamic → calls created by the workflow runner at run time.**

This is the answer to “why not build `TaskInstance`/`child_tasks` from `workflow.md`”.

`TaskDefinitionVersion.child_tasks` is a fixed list created at reload time.
`TaskInstance.get_or_create()` materialises `child_instances` before any code runs.
`AgentTaskRun.apply()` then blindly dispatches them:

- `CHAIN`: for each child, pass the previous result.
- `GROUP`: dispatch all children with the same arguments.

That cannot express:

- `map` — the number of calls is known only after an earlier step returns a list.
- `when` — a step may not run at all, depending on an earlier result.
- per-item inputs — `summary_create(raw_file=element_i)`.
- join — wait for N calls created earlier and keep input order.
- gates — park a step until a human decides.

The framework already proves this: the core `map` task exists because static
`child_tasks` could not fan out. We reuse the same calls, but create them from
a function instead of a manifest.

`child_tasks` remains the right tool for fixed chains/groups. It is not the
workflow graph.

---

## 3. Reuse map

| Workflow concept | Framework piece | Notes |
|---|---|---|
| `task.md` / `workflow.md` | `TaskDefinition` + `TaskDefinitionVersion` | one definition version per tree SHA |
| declared `inputs` / `outputs` | `function_schema` | generated from the YAML contract; useful for UI/tool schemas |
| a step | `AgentTaskCall` | created by the workflow compiler |
| a step dependency | `AgentTaskCall` argument reference | `taskcall_arg_references` |
| fan-out | `AgentTaskCall` per item | result order preserved; any failed item fails the step |
| retry | call-level `max_retries` / `retry_delay` | existing FSM |
| failure propagation | existing dependency cancellation | plus `ENDED_SKIPPED` |
| `on_error: continue` | `max_subtask_errors` tolerance | body stays failed, dependents skip, `failed_steps` records it |
| gate | `HALTED_APPROVAL` + answers | reuses `ask_user` plumbing |
| run history | the ATC tree | no new run table |

What we deliberately do **not** reuse as the graph:

- `TaskDefinitionVersion.child_tasks`
- pre-created `TaskInstance.child_instances`
- `TaskExecutionMode.CHAIN` / `GROUP` for workflow orchestration

---

## 4. Terms

| Term | Meaning |
|---|---|
| **definition** | `task.md` or `workflow.md` in the workspace `workflows/` tree |
| **definition id** | `<domain>/<name>`, e.g. `timeline/summary_create` |
| **definition snapshot** | install-repo tree SHA of the definition folder, extracted on demand |
| **root call** | the `AgentTaskCall` created by `invoke_task` |
| **step call** | an ATC created by the workflow compiler for one step |
| **body call** | the ATC that runs the actual `prompt` / `agent` / `script` work |
| **parse call** | a cheap ATC that coerces the body result into declared outputs |
| **gate call** | an ATC parked at `HALTED_APPROVAL` until a human answers |

---

## 5. Files and layout

```text
<workspace>/
  workflows/
    timeline/
      find_unlinked_raw_files/
        task.md
        get_unlinked_raw_files.py
      summary_create/
        task.md
      ingest_raw_files/
        workflow.md
```

- `workflows/<domain>/<name>/` contains either `task.md` or `workflow.md`.
- Supporting implementation files live next to the definition.
- A definition folder is the versioning unit: its git tree SHA covers every
  file in it.
- The id grammar (`[a-z][a-z0-9_]*` segments, `/` separated, nested domains
  allowed) is defined in `08-task-format.md` §2.

Global/user/project definitions may be added later:

```text
<workspace>/.agentone/workflows/   workspace scope
<project>/.agentone/workflows/     project scope
~/.agentone/workflows/             user scope
<repo>/.agentone/workflows/        global scope
```

The `workflows/` folder sits in the scope's manifest directory, next to
`agents/`, `scripts/` and `skills/` — that is what `InstallRepo` syncs.

Resolution order is workspace → project → user → global. v1 resolves only
the workspace scope; the other rows are reserved. `TaskDefinition` already
carries `parent_workspace` (§6.2), so the remaining scopes can be added
without another migration.

---

## 6. Registration, versioning, snapshots

### 6.1 Lazy registration

Definitions are edited by end users, so requiring `reload_all` is not
acceptable. Registration reuses the install-repo machinery that already
backs manifests and scripts (`registry/install_repo.py`,
`runtime/runtime_folder.py`) instead of adding a second snapshot store.

On `invoke_task(name_or_path)`:

1. Resolve the definition folder.
2. `InstallRepo.for_workspace(...).sync()` the manifest tree into the scope's
   install repo (`<scope>/var/install/`, auto-commit).
3. `repo.tree_sha(def_folder)` — deterministic for identical content, across
   commits and machines.
4. `TaskDefinition.objects.get_or_create(parent_workspace=..., name=<definition id>, group_name=<domain>)`.
5. `TaskDefinitionVersion.objects.get_or_create(task_definition=..., commit=<tree sha>, path=<definition file>, ...)`.
6. Dispatch. The runner extracts `<scope>/var/cache/runtime/<tdv_pk>/` on
   demand via `RuntimeFolder.ensure_folder()`, with the existing
   `.last_used` marker, stale-folder GC (`STALE_SECONDS`) and re-extract from
   the install repo.

`TaskDefinition.name` stores the **full definition id**
(`timeline/summary_create`), not the bare folder name: `unique_together`
covers `name` but not `group_name`, so two domains may not both own a
`check`. `group_name` carries the domain for grouping and UI.

The same happens for every referenced `task.md` step. The TDV's `path` and
`commit` make a run reproducible, and a mid-run edit cannot change
behaviour. A definition edit produces a new tree SHA and therefore a new TDV;
the old run keeps its old version.

The source folder is the fallback when a pinned tree SHA is gone (for example
after an install-repo rebuild), exactly like `RuntimeFolder._extract_tree`
does today. Only the extracted runtime folders are collected; the install
repo keeps the trees, so a pinned version can always be re-extracted.

### 6.2 Why `parent_workspace`

`TaskDefinition` currently has `parent_skill`, `parent_agent`,
`parent_project`, but no `parent_workspace`. Workspace-root workflows would
collide across workspaces and could not be scoped.

Add:

```python
parent_workspace = models.ForeignKey(
    "server.WorkspaceModel",
    default=None, null=True, blank=True,
    on_delete=models.CASCADE,
    related_name="related_task_definitions",
)
```

Update `unique_together` to include `parent_workspace` and add it to
`observable_fields`.

### 6.3 Loader and CLI

Lazy registration is the source of truth, so `reload_all` does not have to
create workflow definitions. Two helpers are still useful:

- Pass `parent_workspace` through `load_scope_dir()` /
  `load_scripts_manifest()` so a definition can be pre-registered explicitly.
- A `manage.py workflow validate|list|run` command for CI and for users who
  want offline validation (after the gates slice).

A definition registered by the loader and later edited on disk simply gets a
new TDV on the next `invoke_task`.

---

## 7. Definition model changes

### 7.1 New execution modes

Add to `TaskExecutionMode`:

```python
WORKFLOW_TASK = "WORKFLOW_TASK"   # reads task.md; type: prompt | agent | script
WORKFLOW = "WORKFLOW"             # reads workflow.md; compiles steps
```

Both are `TaskType.TASK` and are dispatched by `invoke_task`, not by
`session.get_task`.

The TDV `path` points at the definition file inside the definition folder.

The declared `inputs`/`outputs` are stored in `function_schema` as a JSON
schema-like structure. This gives the UI a form and later lets the same
definition be exposed as an LLM tool without a second schema language.

### 7.2 Do not overload `SCRIPT`

`TaskExecutionMode.SCRIPT` has a different contract: positional args → CLI,
keyword args → JSON on stdin. The workflow `script` contract is:

```text
TASK_INPUT_<NAME>, WORKSPACE_ROOT, TASK_DIR, TASK_ID
body is the full script
stdout is the result
```

Keeping `WORKFLOW_TASK` as the single mode for all three `task.md` types
avoids overloading `SCRIPT` and keeps the contract exact.

---

## 8. Invocation facade

```python
call = invoke_task(
    "timeline/ingest_raw_files",       # id or path
    session=session,
    limit=10,                          # declared inputs as kwargs
)
# call is an AgentTaskCall; returning it from a task triggers auto-await
```

The facade never blocks. Declared inputs are plain keyword arguments, not a
nested `inputs={...}` dict.

The signature is the one in `08-task-format.md` §9:

```python
def invoke_task(
    task: str,
    *,
    session: Session,
    workspace_root: Path | None = None,
    **inputs,
) -> AgentTaskCall:
    ...
```

`session` is explicit and has no default. Cron, CLI, and tools pass their
own session; nothing is inferred from a thread-local.

### 8.0 Re-invocation

`TaskInstance.get_or_create` already dedupes on definition version, session,
session version, arguments and options. `invoke_task` adds a lookup for the
existing root call on that instance:

- active or ended successfully → return it unchanged (resume, no duplicate
  side effects),
- ended in failure → create a new call,
- no call → create and dispatch.

Step calls are compiled deterministically from step ids and resolved inputs,
so the reuse reaches the whole tree: re-dispatching an interrupted run
continues with the calls that already exist. Explicit replay/force options
belong to the UI (not v1).


### 8.1 Resolution

- Resolve by definition id or filesystem path, through the workflow registry.
- **Never** through `session.get_task` / `session.get_tool`.
- The workflow definition is the authorization boundary. The calling agent does
  not need the step names in its `tasks:` allowlist.
- Guardrails (filesystem access, shell/python checks, approvals) still run per
  call, because the calls go through the normal scheduler.

### 8.2 Execution branch

`AgentTaskRun.create()` already falls back to the pinned TDV when
`session.get_task()` returns `None`. `AgentTaskRun.apply()` does not: it calls
`session.get_task()` and raises when unresolved.

Add an early branch in `apply()` for the two new modes:

```python
if mode in (WORKFLOW_TASK, WORKFLOW):
    result = execute_definition(self, mode)
    # same result_json / WAITING_RESULTTASKS handling as CHAIN/GROUP
```

`execute_definition` reads the TDV path directly. It does not need a
`BoundTask` from the session allowlist.

`is_function_step` stays `False` for these modes so the continuation-repoint
logic is not involved.

### 8.3 Bound tool

The agent-facing entry point is a thin wrapper that carries `_session`:

```python
def workflow_run(_session: Session, task: str, **inputs) -> AgentTaskCall:
    return invoke_task(task, session=_session, **inputs)
```

The tool is allowlisted per agent; the facade itself is not. It only passes
the session through — no parsing, no validation, no policy of its own.

---

## 9. Execution model

### 9.1 Root run

1. `invoke_task` creates the root ATC on the `WORKFLOW` TDV.
2. `execute_definition` loads the validated workflow.
3. It compiles steps into calls.
4. It returns a `collect` call (or a dict of refs) as the root result.
5. Existing auto-await resolves it.

The ATC tree is the run history:

```text
workflow/timeline/ingest_raw_files        root
├── timeline/find_unlinked_raw_files       step
├── workflow_map(create)                   step
│   ├── timeline/summary_create[0]
│   ├── timeline/summary_create[1]
│   └── ...
├── workflow_map(verify)
└── timeline/report_checks
```

### 9.2 Step shape

Every step is compiled into up to three calls:

```text
step wrapper  (when / skip / dispatch)
  └── body call       (prompt | agent | script | subworkflow)
        └── parse call  (typed outputs; downstream references point here)
```

- **wrapper**: evaluates `when`, checks skip inputs, dispatches the body.
- **body**: the actual work.
- **parse**: cheap, deterministic; coerces raw output to declared types and
  named outputs.

Downstream references point at the parse call, so they receive typed values.

For `script` the body can parse its own stdout; the parse call is then an
identity/validation step. Keeping it uniform simplifies the compiler.

### 9.3 Prompt adapter

Follows `update_timeline.py`:

1. Render the body with inputs.
2. Dispatch `llm_query` / `call_llm_direct` as a child ATC:
   `messages=[{"role": "user", "content": rendered}]`.
3. Return the child call.
4. The parse call extracts `content` and coerces to the declared output.

No blocking, no `get_result()`.

### 9.4 Agent adapter

Follows `update_timeline.py`'s `double_check_summary`, with one deliberate
difference:

1. Render the instruction with inputs.
2. Create a **fresh child session** — never a fork of the caller's chat.
3. `child_session.add_user_message(parts)`.
4. Return that call.
5. The parse call extracts the child's authoritative `final_result` and coerces
   it.

Fresh session per step means steps share no chat context with the caller or
with each other; the rendered instruction must be self-contained. Optional
`agent:` in `task.md` selects a named subagent. `model` is the session model
in v1 (only `default`); `tools` absent = inherited, `[]` = no tools.
`max_steps` maps to the agent step limit.

The parse helper should reuse the logic of
`.agentone/scripts/subagents/ingest_subagent_result.py` (`_resolve_result`):
`final_result` is authoritative; plain text is a partial result.

### 9.5 Script adapter

- Body is the full script.
- Interpreter: `bash` (default), `zsh`, `sh`, `python3`.
- `bash`/`zsh` get `-euo pipefail`; `sh` gets `-eu`.
- `cwd`: workspace (default) or task folder.
- Env: `TASK_INPUT_<NAME>`, `WORKSPACE_ROOT`, `TASK_DIR`, `TASK_ID`.
- stdout is the result; stderr is log.
- non-zero exit → failure.
- timeout from `timeout`.
- Output coercion happens in the script runner or the parse call.

### 9.6 Fan-out (`map`)

A step with `map` compiles to a `workflow_map` wrapper:

1. Resolve the list value.
2. Empty list → success with `[]`, no calls.
3. Build per-item kwargs from `inputs` templates and the `as` variable.
4. Create one body call per item, in input order.
5. Create one parse call per item.
6. Return the list of parse calls, in input order.

The wrapper is preferable to the core `map` task because the per-item parse
call is part of the step contract, and the wrapper owns retry and timeout per
item.

Result order is input order and a successful step always has one entry per
input. **One failed item fails the step**: the `map` step is a loop, and a
loop that raises does not return a half-filled list. Other items that were
already running may finish, but their results are discarded. Retry applies per
item before that.

That is the behaviour a normal author expects, and it keeps typed lists free
of `None`. Item-level tolerance is a data decision and belongs in the task:
declare `outputs: {ok, error}` and return the failure as a value. `on_error:
continue` is therefore still forbidden on `map` — a second tolerance layer
would make the result ambiguous.

`concurrency` is a call option (`limit_per_instance_parallel_runs`) on the
item calls. Default 1; with `N > 1` admission follows input order but runs may
overlap, so completion order is free. No boolean `parallel`.

Each `map` step gets its **own** `TaskInstance`. The framework's `map` task
shares one instance across a batch, which is why two batches of the same
target task interleave; separate instances keep a workflow's batches
independent and make `concurrency` a per-step guarantee.

### 9.7 `when` and `ENDED_SKIPPED`

Add:

```python
ENDED_SKIPPED = "ENDED_SKIPPED", "Skipped by condition or dependency"
```

Semantics:

- The step wrapper evaluates `when`.
- False → wrapper ends `ENDED_SKIPPED` without dispatching the body.
- A dependent whose argument reference ended `ENDED_SKIPPED` ends
  `ENDED_SKIPPED` without executing.
- A dependent whose reference failed/cancelled keeps the existing cancel
  behavior.
- `ENDED_SKIPPED` is terminal, not retried, and does not count as a failure.
- The workflow root tolerates skipped outputs: `workflow_collect` sets
  `tolerate_missing_refs` (§9.11).
- An empty `map` is success with `[]`, not skip.

Needed changes:

- `TaskCallStatusDetail.ENDED_SKIPPED`.
- `TaskCallStateMachine.skip()`: `ACTIVE_RUNNING`/`ACTIVE_QUEUED` → `ENDED`.
- `CallScheduler.on_arg_reference_task_ended()`: branch on skip and propagate.
- `RunScheduler` tolerance/aggregation: skip is not an error.

### 9.8 `needs`

`needs: [id]` creates an edge without passing a value.

Encode it as an argument reference with a reserved `__needs__` key, so the
existing dependency machinery handles it. The step wrapper ignores that key.
`dont_start_before` is not used: it is a timestamp, not a dependency, and it
would not propagate a failed or skipped prerequisite.

### 9.9 Retry and `on_error`

- `retry.attempts`/`delay` → `max_retries = attempts - 1` and
  `retry_delay` (seconds) on the body call. `attempts` includes the first
  try; the framework field counts the retries after it.
- `AgentTaskCall.create` treats `max_retries=0` as falsy and falls back to
  the instance default. The compiler must therefore set the field
  explicitly (or use an instance without a default) so `attempts: 1`
  really disables retries.
- Retry is per item in a `map`.
- Retry on a `workflow:` step is allowed. Re-running a subworkflow can repeat
  side effects; the definition author owns that decision.
- `timeout` on a step overrides the task's own timeout; on `map` it applies
  per item.
- Default `on_error: fail`.
- `on_error: continue`: set `max_subtask_errors=1` on the wrapper (or a
  dedicated tolerance) so a failed body does not cancel the run. The body
  stays `ENDED_FAILURE_*` and is recorded in the result's `failed_steps`;
  its parse call ends `ENDED_SKIPPED`, so dependents skip. Independent
  branches continue.
- No automatic repair of invalid JSON. Invalid output → `ok=False` / skip.
- No rollback. Written artifacts remain.

### 9.10 Gates

A gate is an ATC that parks at `HALTED_APPROVAL`, using the same mechanism as
`ask_user`.

```yaml
- id: review
  gate:
    title: "Beleg {{ inputs.partner }} prüfen"
    instructions: ...
    actions:
      - id: approve
        label: "Freigeben"
        description: "Bucht ..."
      - id: reject
        label: "Ablehnen"
```

Mapping:

- `instructions` + rendered inputs → question text.
- `actions` → options (`label` shown, `description` as option description).
- label → action id map stored in the call args.
- answer → `decision` = action id.
- `allow_free_text: true` → a free-text field next to the actions; the text
  sets `decision: null` and `comment` = the text. Default `false`.
- `title` → gate card title, not the question `header`.

Reuse:

- `HALTED_APPROVAL`
- `CallScheduler.answer_question_call`
- `webui` question card and `_answer_question`
- resume-on-approval

Caveats:

- The `ask_user` validator enforces `MIN_OPTIONS = 2`, `MAX_OPTIONS = 4` and
  `MAX_HEADER_LEN = 12` (`runtime/user_questions.py`). Gates need at least
  one action, may have more than four, and use a free-text title — so the
  gate normalizer must bypass those LLM-facing limits and must not map the
  title to `header`.
- `ask_user` accepts free text unconditionally today ("Other"). Add an
  `allow_free_text` parameter (default `true`, so the tool keeps its
  behaviour); the gate passes `false` unless it opts in.
- Gate steps do not accept `map`, `concurrency`, `retry` or `on_error`.
  `when` is allowed and ends the gate `ENDED_SKIPPED`.
- `assignee`, roles and deadlines are later.

### 9.11 Workflow outputs

Every workflow output has `from`.

The compiler creates a `workflow_collect` call whose arguments reference the
calls that produce the values:

```text
workflow_collect(summaries=<create__map>, checks=<verify__map>)
```

A `map` step resolves to the ordered list of its items' parse calls, so the
collect call depends on the whole batch without one argument per item. For a
single step the reference is that step's parse call.

It validates declared types and returns the output dict. The root ATC returns
that call, so auto-await resolves the whole run.

If a workflow output references a skipped or failed step, the key is still
present with value `null`. Declared outputs never disappear: a GUI, a cron
report or a follow-up task always sees the same shape, with `failed_steps`
explaining what is missing.

So the `workflow_collect` call is created with `tolerate_missing_refs=True`: a
skipped or failed argument reference resolves to `None` instead of propagating
skip/cancel into the collect call. The collect call itself always ends
successfully — it is a gatherer, not a step. The workflow run branch then turns
`ok=False` into a failed run whose `result_json` is the full `TaskResult` (not
an exception string), so the UI shows a red run and still has the outputs,
`failed_steps` and `step_counts`.

The result carries `failed_steps` (step ids that failed, including tolerated
ones) and `step_counts` (`succeeded`, `failed`, `skipped`, `cancelled`, one per
step). `ok` is `False` when the run failed; tolerated failures keep `ok` `True`
and still appear in `failed_steps`.

---

## 10. Error taxonomy

| Situation | Result |
|---|---|
| definition missing / invalid | error before dispatch |
| unknown step id / reference | error before dispatch |
| unknown step input or input type mismatch | error before dispatch |
| cycle in graph | error before dispatch |
| `map` without `as` | error before dispatch |
| `when` not boolean | error before dispatch |
| `on_error: continue` on a `map` | error before dispatch |
| `timeout` not an integer ≥ 1 | error before dispatch |
| `retry` / `on_error` / `map` on a gate | error before dispatch |
| missing required input | error before dispatch |
| script exit ≠ 0 | body fails; wrapper/parse follows policy |
| step `timeout` | body fails |
| LLM/agent returns nothing | parse fails |
| output type mismatch | parse fails |
| `when` false | `ENDED_SKIPPED` |
| dependency skipped | dependent `ENDED_SKIPPED` |
| dependency failed | dependent `cancelled` |
| one `map` item failed | step fails, no output |
| workflow output from a skipped/failed step | `null` |

Definition errors may raise. Runtime errors live in the ATC result so the
workflow can apply `on_error`.

---

## 11. Files to add

### Runtime

```text
runtime/workflows/
  __init__.py
  errors.py              # DefinitionError, ValidationError, GatePending
  definitions.py         # TaskDef, WorkflowDef, StepDef, GateDef, RetrySpec
  parser.py              # frontmatter + exactly one steps block
  validate.py            # schema + graph validation
  expressions.py         # restricted `when` evaluator
  references.py          # {{ }} parsing, typed passthrough, interpolation
  types.py               # type checking/coercion
  registry.py            # resolve id/path -> definition; workspace/project/user/global
  registration.py        # install-repo sync, tree SHA, TaskDefinition/TDV get_or_create
  dispatch.py            # invoke_task
  execute.py             # AgentTaskRun branch: run task.md / workflow.md
  adapters.py            # prompt / agent / script execution
  steps.py               # compiler: wrapper, map, parse, collect, gate
  results.py             # raw-result unwrapping, final_result extraction
```

### AgentOne scripts

The compiler emits calls to generic helper tasks. They live in:

```text
.agentone/scripts/workflows/
  scripts.md
  workflow_run.py          # task/tool facade (bound _session wrapper)
  workflow_step.py         # when + dispatch + skip
  workflow_map.py          # per-item calls + parse calls
  workflow_gate.py         # ask_user payload + decision normalization
  workflow_parse.py        # output coercion/validation
  workflow_collect.py      # workflow-level outputs
```

The helpers are internal `TaskType.TASK` entries. `workflow_run` may be
exposed as a tool, but the step helpers should not be LLM-callable.

### Core edits

| File | Change |
|---|---|
| `server/models/enums/task_enums.py` | `WORKFLOW_TASK`, `WORKFLOW`, `ENDED_SKIPPED` |
| `server/models/tasks/task_definition.py` | `parent_workspace` FK, unique_together, observable fields |
| `server/models/tasks/agent_task_run.py` | early branch for the two modes; use pinned TDV/path; map `ok=False` to a failed run with the full `TaskResult` |
| `runtime/tasks/call_fsm.py` | `skip()` transition |
| `runtime/tasks/call_scheduler.py` | skip propagation (skip is not failure); `tolerate_missing_refs` for collect |
| `runtime/tasks/run_scheduler.py` | skip handling in tolerance/aggregation |
| `registry/loader/load_project_folder.py` | pass `parent_workspace` |
| `registry/loader/load_scripts_manifest.py` | accept/pass `parent_workspace` |
| `runtime/runtime_folder.py` | `_scope_for` must honour `parent_workspace` |
| `runtime/user_questions.py` | `allow_free_text` on `ask_user` (default `true`) |
| `server/management/commands/workflow.py` | validate / list / run (after the gates slice) |
| migration | `parent_workspace` on `TaskDefinition` |

`runtime/tasks/bound_task.py` only needs a guard if synchronous
`get_task(...).call()` is ever used on the new modes. `invoke_task`
should use `TaskInstance.apply_async`, not `BoundTask.call`.

---

## 12. Example: compiled run

Definition:

```yaml
steps:
  - id: find
    task: timeline/find_unlinked_raw_files

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
    concurrency: 4

  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"
    as: summary
    inputs:
      timeline_item: "{{ summary }}"

  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"
```

The workflow frontmatter declares `outputs: {summaries, checks}`; only the
`steps` block is shown.

Compiled calls:

```text
find__wrap
  └ find__body
      └ find__parse

create__map
  ├ create[0]__body
  │   └ create[0]__parse
  ├ create[1]__body
  │   └ create[1]__parse
  └ ...
      (all parse calls returned as the map result, input order)

verify__map
  └ ... same shape, depends on create__map

report__wrap
  └ report__body
      └ report__parse

collect(summaries=create__map, checks=verify__map)
```

Scheduler behaviour:

- `create__map` waits for `find__parse`.
- Each `create[i]__body` gets its own `raw_file`.
- `verify` waits for the whole create batch (barrier).
- `report` waits for the whole verify batch.
- Retries apply per body call.
- A `when` false on any wrapper yields `ENDED_SKIPPED` and skips the subtree.

---

## 13. Sessions

The root run uses the caller's session: `invoke_task(..., session=...)`.
Cron, CLI and tools pass their own; nothing is inferred from a thread-local.

Agent steps do not share it. Each `agent` step creates a **fresh child
session** (D17), so a workflow does not pollute the caller's chat and steps do
not see each other's history. The rendered instruction must be
self-contained.

A dedicated `workflow:<id>` root session — clean run tree, isolated queue,
good for long/cron runs — is still a possible later option. The API already
takes the session, so it needs no signature change.

---

## 14. Testing

### Pure (no DB)

- Frontmatter parsing; exactly one `steps` block.
- Schema validation: duplicate ids, missing `as`, bad `concurrency`, bad
  `when`, unknown types.
- Reference resolution: typed passthrough vs interpolation, `\{{` escaping.
- Expression evaluator: comparisons, `and`/`or`/`not`, literals, rejected
  calls/arithmetic.
- Graph: unknown refs, cycles, `needs`.
- Output coercion: `str`, `path`, `int`, `bool`, `list[...]`, `json`; one
  surrounding code fence is stripped, extra text is not.
- Script runner: env vars, interpreters, cwd, timeout, non-zero exit,
  temp-file execution (`$0`, `__file__`), closed stdin.
- Gate validation: 1..N actions, unique ids, no `map`/`retry`/`on_error`.

### Execution (fake session/executors)

- Sequential workflow.
- `map` order and empty list.
- `concurrency` admission order.
- `map` item failure fails the step; already-running items may finish.
- `when` → skip; dependent skip.
- `on_error: continue`.
- Retry.
- Step `timeout` override.
- Named outputs and collect validation (skipped/failed → `null`).
- Gate decision mapping and `allow_free_text: true` → `decision: null`.

### Framework integration (DB)

- Lazy registration creates one TaskDefinition + TDV per install-repo tree
  SHA.
- Editing a definition creates a new TDV; the old run keeps the old snapshot.
- Re-invoking with the same session and inputs returns the existing root call.
- Definition ids with nested domains resolve and store the full id in
  `TaskDefinition.name`.
- `invoke_task` bypasses agent allowlists but still enforces
  guardrails.
- Step ATCs appear in the run tree with the expected dependency edges.
- `ENDED_SKIPPED` propagates and is not counted as failure.
- A failed body cancels dependents; `on_error: continue` does not.
- Gate halts at `HALTED_APPROVAL`, answer resumes, `decision`/`comment` reach
  the next step.
- Retry re-runs the body, not the wrapper.
- `needs` ordering without data flow.
- Mid-run definition edit does not affect the running snapshot.
- `retry: {attempts: 1}` disables an inherited retry.
- Two `map` steps on the same task do not interleave; each keeps its own
  `TaskInstance`.
- A gate with one action and a gate with six actions both render and
  normalize.
- A gate `when: false` ends `ENDED_SKIPPED` without a question card.

---

## 15. Decisions log

| # | Decision |
|---|---|
| D1 | Reuse `TaskDefinition`/`TaskDefinitionVersion`/`TaskInstance`/`AgentTaskCall`/`AgentTaskRun`; no new scheduler. |
| D2 | Definitions are static; the workflow graph is dynamic. No `child_tasks` for steps. |
| D3 | `prompt`/`agent` are thin adapters using `llm_query` and `spawn_subagent` + `add_user_message`. |
| D4 | Add `ENDED_SKIPPED` with skip propagation. |
| D5 | Gates reuse `ask_user` / `HALTED_APPROVAL` / answers. |
| D6 | Add `parent_workspace` to `TaskDefinition`. |
| D7 | `invoke_task` resolves by name/path directly; no `session.get_task`. |
| D8 | Definitions are snapshotted by install-repo tree SHA; mid-run edits do not apply. |
| D9 | Run session (caller vs child) is deferred. |
| D10 | The API is `invoke_task(task, *, session, workspace_root=None, **inputs)` and returns an `AgentTaskCall`; there is no blocking variant. |
| D11 | The agent-facing entry point is the thin `workflow_run(_session, ...)` wrapper. |
| D12 | Definitions are versioned in v1 (tree SHA + runtime snapshot); the pinning UI is later. |
| D13 | `on_error: continue` leaves the step `ENDED_FAILURE_*`, records it in `failed_steps`, and skips dependents. |
| D14 | Gates have no fixed action limit; the gate normalizer bypasses `ask_user`'s 2–4 options and 12-char header limits. |
| D15 | `on_error: continue` is not allowed on a `map` step. |
| D16 | `TaskResult` carries `ok`, `failed_steps` and `step_counts`; tolerated failures do not flip `ok`. |
| D17 | An `agent` step always gets a fresh child session; no fork, no shared chat context. |
| D18 | `tools` absent = inherited; `tools: []` = no tools. `model` is the session model in v1. |
| D19 | `map` admission follows input order only; completion order is free. |
| D20 | Any failed `map` item fails the step; per-item tolerance belongs in the task. |
| D21 | A step may override `timeout`; per item on `map`. |
| D22 | Gates support `allow_free_text` (default `false`); free text → `decision: null`, `comment` = text. |
| D23 | Outputs of skipped/failed steps are `null`, never absent. |
| D24 | Snapshots reuse the install repo + `RuntimeFolder`, not a new cache. |
| D25 | Re-invocation returns the existing root call while active or after success. |
| D26 | Retry on a subworkflow is allowed; `__needs__` argument key is accepted for v1. |

---

## 16. Not in v1

- Nested `map` (use subworkflows).
- `any` / `n_of_m` joins.
- A workflow-wide concurrency budget (only per-step `concurrency` for now).
- Trigger/schedule definitions (framework owns cron).
- A dedicated gate card (reuse question card first).
- `assignee`, roles, deadlines.
- Version pinning UI and workflow run list UI.
- Migration of existing external braindumps (incremental follow-up).

---

## 17. First implementation slice

One real workflow end to end:

```text
find (script) → create (agent, map, concurrency 1) → verify (agent, map) → report (script)
```

Required for the slice:

1. Parser + validator + expressions + output coercion.
2. Lazy registration + snapshot + `parent_workspace`.
3. `invoke_task` + `AgentTaskRun` branch.
4. Script adapter.
5. Prompt adapter and agent adapter.
6. `workflow_step` (when/skip), `workflow_map`, `workflow_parse`,
   `workflow_collect`.
7. `ENDED_SKIPPED` and propagation.
8. Tests for the compiled ATC tree.

Gates are the next slice, then the management command and UI.

---

## 17. Implementation status

Shipped in this tree:

| Area | State |
|---|---|
| Parser, validator, expressions, references, type coercion | `runtime/workflows/{parser,validate,expressions,references,types}.py` |
| Lazy registration + install-repo tree SHA + digest-guarded sync | `runtime/workflows/{registry,registration}.py` |
| `invoke_task` facade (re-invocation reuses the existing call) | `runtime/workflows/dispatch.py` |
| `WORKFLOW_TASK` / `WORKFLOW` branch in `AgentTaskRun.apply()` | `runtime/workflows/execute.py` |
| Script / prompt / agent adapters | `runtime/workflows/adapters.py` |
| Compiler (wrapper, map, collect, gate) | `runtime/workflows/steps.py` |
| Helper tasks + `workflow_run` tool | `.agentone/scripts/workflows/` |
| `ENDED_SKIPPED`, skip propagation, tolerant gatherer | `call_fsm`, `call_scheduler`, `run_scheduler` |
| Gates (park at `HALTED_APPROVAL`, answer → `decision`/`comment`) | `workflow_gate` + question card |
| Offline `manage.py workflow list|validate` | `server/management/commands/workflow.py` |
| Definition catalog (list, validate-before-save, templates) | `runtime/workflows/catalog.py` |
| Run controls (start, pause, resume, stop, re-run, gate answers) | `runtime/workflows/runs.py` |
| Run read model (layers, steps, map items, outputs) | `runtime/workflows/inspect.py` |
| Live run queries + observable keys | `runtime/observable_queries/flows.py` |
| Flows UI (`/app/flows`) | `webui/features/flows/`, `webui/templates/flows/` |
| Tests | `server/tests/test_workflows_{pure,execution,catalog,runs,views}.py` |

Deliberate deviations from the plan above:

- **One parse stage per `task.md`, not per step.** The `WORKFLOW_TASK` run
  creates the body call *and* a `workflow_parse` call, and returns the parse
  call. A step wrapper therefore returns the task call directly; there is no
  second parse layer per step. The tree is
  `step → task.md → (body, parse)`.
- **`map` lives in `workflow_step`** (`step.map` + `step.map_expr`); there is
  no separate `workflow_map` task.  The wrapper creates one task call per
  item, each on its own private instance so batches never interleave.
- **`ENDED_SKIPPED` is requested by a sentinel**, not decided by the helper
  FSM: a helper returns `{"__workflow_skip__": True}` (or
  `{"__workflow_fail__": "..."}`) and `AgentTaskRun.apply()` strips the key and
  performs the transition. Helpers only return values.
- **Reference failure policy.** `__on_ref_failure__` on a call's arguments
  selects `cancel` (default), `skip` (parse stage) or `wait`
  (`workflow_collect`, the `tolerate_missing_refs` behaviour).
- **Tolerance uses `max_subtask_error_rate=100`** for `on_error: continue`
  (any number of failed prerequisites), and `AgentTaskRun` now takes the
  call's tolerance/limits (`_pick_up_and_create_run`), so a call-level
  override actually reaches the run.
- **A failed call keeps its result**: `TaskCallStateMachine.fail()` accepts the
  run id, so `call.get_result()` returns the full `TaskResult` (or the
  failing ref) instead of `None`.

### Flows UI

The rail's **Flows** entry (`/app/flows`) replaces the old "Data flows" link
for this feature. The legacy collections pages still exist by URL but are no
longer linked from the rail or the section list.

- **Definitions.** Each definition is a `task.md` or `workflow.md` under a
  scope's workflows folder: `~/.agentone/workflows/<domain>/<name>/` (user
  scope, editable), `<repo>/.agentone/workflows/...` (global scope), or a
  project/workspace folder (its `workflow_dir`, else `workflows/`). The catalog
  is `runtime/workflows/catalog.py`; the UI lists every scope in its own
  section, labelled with the owning project/workspace, and shows the source,
  steps, outputs, location and storage folder. User, project and workspace
  definitions are editable; repo definitions are read-only. A new definition
  can be saved to the user home, a project or a workspace. Saving parses and
  validates the source in a temporary folder first, so an invalid draft never
  replaces a working definition. Kind is inferred from `type:` in the
  frontmatter, and changing kind removes the other of the two files.
- **Runs.** Starting a definition creates a fresh `WORKFLOW_RUN` session on its
  owning workspace — the workspace itself, or the project's primary workspace
  for project-level definitions; user/global definitions stay on the AgentOne
  home workspace. That keeps the run's steps in the same scope and gives every
  run its own call subtree, event scope and session folder. Re-run starts
  another session on the same workspace with the same inputs. Start, pause,
  resume, stop and re-run live in `runtime/workflows/runs.py`; the run view
  model is `runtime/workflows/inspect.py`.
- **Pause/resume reuse the session controls.** Pausing holds new work: steps
  already running finish, and a gate answered while paused stays queued until
  resume. Agent subsessions inherit the pause.
- **Stop ends the root first.** The root call is set to `ENDED_STOPPED`
  before the subtree is cancelled, so a user stop reads as *stopped*, not as a
  failure, and the cancel cascade cannot flip it to failed.
- **Gates** are answered from the run page (`runs.answer_gate`): one of the
  action labels, or a free-text comment. The answer becomes the step's
  `decision` / `comment` output.
- **Live refresh.** The run list subscribes to `AgentTaskCall` and
  `SessionModel`; the run body subscribes to `AgentTaskCall:<root>` and
  `SessionModel:<session_pk>`. Both are server-registered through the normal
  `render_fragment`/`render_page` path (no client-side watch POST).

Run-control and view tests: `server/tests/test_workflows_runs.py` (session
isolation, pause holds/resumes, stop, re-run, map progress, gates) and
`server/tests/test_workflows_views.py` (routes, forms, validation, actions).

Still deferred: pre-registration through `load_scope_dir` /
`load_scripts_manifest`, a dedicated gate card, nested `map`, and UI for
pinning definition versions.