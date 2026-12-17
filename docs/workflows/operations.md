# Running and operating workflows

**Scope:** how definitions are executed, versioned and controlled; the Flows
UI, sessions, the CLI, troubleshooting and the engine layout.

---

## 1. Flows UI

The left rail's **Flows** entry is `/app/flows`.

| Route | Screen |
|---|---|
| `/app/flows` | run list (active and finished) |
| `/app/flows/runs/<pk>` | one run: status, controls, graph, steps, outputs |
| `/app/flows/definitions` | definition catalog, grouped by scope |
| `/app/flows/definitions/new` | create from a template |
| `/app/flows/definitions/<id>` | View mode (facts, inputs → outputs, prose/script, steps as cards, run form) with a Source toggle |
| `/app/flows/definitions/<id>/run` | start a run (POST) |

### Scopes in the catalog

The catalog shows global, user, project and workspace definitions. Only the
**user** scope (`~/.agentone/workflows/`) is editable; the repo, projects and
workspaces are read-only there. Runs started from the UI must come from the
user or global scope — project/workspace runs are not wired up yet.

Only **top-level** definitions are listed: the first folder on a path that
holds a `task.md` / `workflow.md`. A workflow that keeps its steps in child
folders (for example `timeline/daily_summary/find_stall`) appears once, as the
workflow; the step tasks are not separate catalog rows. Each row shows the
title, id, description and step count, plus an `Inputs → Outputs` strip with the
declared names and types; the row links to the detail page with the full source.

### Validation status

The catalog parses **and** validates every definition, the same checks the
`manage.py workflow validate <id>` CLI and the dispatcher run: step targets must
resolve, references must exist, types must line up, the graph must be acyclic.
The card's top-right symbol shows the result (`✓` valid, `!` warnings, `✕`
errors) and the detail page lists the actual messages.

Warnings are non-fatal authoring issues: unknown frontmatter keys (a typo such
as `ouputs:` would silently drop declarations) and declared inputs that nothing
uses. Prompt/agent task bodies are scanned for input use; script bodies read
their inputs from the environment, so they are not checked. A definition with
warnings still runs.

The card's status reflects the current files on disk; editing a definition on
the detail page revalidates it before writing.

### Definition detail

The detail page opens in **View** mode: scope/file/folder facts, the declared
inputs → outputs, the rendered prose (prompt/agent instructions, or script
body), and one card per workflow step. A step card uses the same layout as the
catalog rows — resolved task/workflow title, id, description, inputs/outputs and
validation status — and links to that definition. Gate steps show their actions
instead. The **Source** toggle shows the raw markdown editor; a save that fails
validation reopens on Source with the error.

### Editing safely

- Saving parses and validates the source in a temporary folder **before**
  writing, so an invalid draft never replaces a working definition.
- Kind is inferred from `type:` in the frontmatter (`workflow` → workflow,
  anything else → task).
- Changing the kind removes the other of `task.md` / `workflow.md`, so a folder
  always keeps exactly one definition file.
- Creating a definition refuses an id that already exists in the **global or
  user** scope.
- Domain and name must be `[a-z][a-z0-9_]*`.

### Starting a run

The run form is generated from the declared inputs:

- `bool` → `true`/`false`,
- `list[...]` → one item per line,
- `json` → parsed JSON text,
- everything else → text.

Starting a run creates a **fresh `WORKFLOW_RUN` session** on the AgentOne home
workspace (`flow:<id>:<random>`). Every run therefore has its own call subtree,
event scope and session folder. If dispatch fails, that session is deleted
again.

The run's `workspace_root` is that session's workspace (the AgentOne home
workspace for UI runs). A run started through `invoke_task` uses the calling
session's workspace instead.

---

## 2. Run lifecycle

Every run is one session; the existing session controls therefore apply to
exactly one run.

| Action | Behaviour |
|---|---|
| **Pause** | No new task runs start; steps already running finish. A gate answered while paused stays queued until resume. Agent subsessions inherit the pause. |
| **Resume** | Queued work continues. |
| **Stop** | The root call ends `ENDED_STOPPED` *first*, then the subtree is cancelled. A user stop reads as stopped, not as a failure. Returns the number of cancelled calls. |
| **Re-run** | Starts a new session with the same user inputs. Nothing is reused from the old run. |

### Live refresh

- The run list subscribes to `AgentTaskCall` and `SessionModel`.
- The run body subscribes to `AgentTaskCall:<root>` and
  `SessionModel:<session_pk>`.

Both are server-registered through the normal `render_page` /
`render_fragment` path; there is no client-side watch POST. See
`docs/htmx-sse.md` and `docs/observables-migration.md`.

### Gates

A gate parks its call at `HALTED_APPROVAL`. The run page shows the question
card; the user picks an action label or writes free text (if
`allow_free_text: true`). The answer is merged into the call arguments, the
call resumes, and the gate task maps the label back to the action id:

```json
{"decision": "approve", "comment": ""}
```

Free text yields `decision: null` and the text in `comment`.

---

## 3. Sessions

| Actor | Session |
|---|---|
| Root run from Python/cron/tool | the caller's session (`invoke_task(..., session=...)`) |
| Root run from the UI | a new `WORKFLOW_RUN` session on the AgentOne home workspace |
| `prompt` step | one `call_llm_direct` call; no session |
| `agent` step | a **fresh child session** per step (`SUBTASK_DELEGATE`) |
| gate | its own call in the root session |

An `agent` step never forks the caller's chat and never shares context with
other steps. The engine prepends a short contract and the current time and
working directory; the rendered instruction must be self-contained. Child
sessions carry a `workflow:` group key for the UI.

The child session inherits the run session's **model and routing policy**
(`aimodel`, route pin/target/failover/wait/constraints, local-only, key and
rate-limit policy, reasoning effort/precision/thinking); its own agent still
supplies tools, access, limits and prompts. This holds even when the step names
a different `agent:`, so every step of a run uses the model the run started
with. A `prompt` step gets the same model because `call_llm_direct` resolves
through the caller session.

---

## 4. Versioning and snapshots

Definitions are edited by end users, so **no `reload_all` is required**.
Registration is lazy and happens on `invoke_task`:

1. Resolve the definition folder in scope order.
2. Sync the scope's manifest tree into its install repo, but only when the
   folder's content digest changed (a marker lives under `var/cache/workflows/`).
3. Take the folder's git **tree SHA**; it is deterministic for identical
   content, across commits and machines.
4. `TaskDefinition.get_or_create(name=<full id>, parent_workspace/parent_project,
   group_name=<domain>)`.
5. `TaskDefinitionVersion.get_or_create(task_definition, commit=<tree SHA>, …)`.
6. Dispatch on that pinned version.

The TDV `path` points at the definition file inside the folder. Every referenced
`task.md`/`workflow.md` step is pinned the same way, recursively through
nested workflows; the root call stores the step versions in `__step_tdvs__`,
keyed by absolute definition id, and step wrappers forward the map into
nested workflow calls so their steps resolve at run time too.

At run time the folder is extracted on demand into

```text
<scope>/var/cache/runtime/<tdv_pk>/
```

by `RuntimeFolder`, with the usual `.last_used` marker, stale-folder cleanup and
re-extraction from the install repo. There is no second cache.

Consequences:

- Editing a definition mints a **new** version; a running run keeps its old
  snapshot. A mid-run edit cannot change behaviour.
- Identical content reuses the existing row.
- An old pinned version can always be re-extracted from the install repo.
- The source folder is only a fallback when the pinned tree is gone.

---

## 5. Invocation and reuse

```python
from runtime.workflows.dispatch import invoke_task

call = invoke_task(
    "timeline/ingest_raw_files",
    session=session,
    limit=10,
)
```

The engine adds two reserved arguments itself (`workspace_root`,
`__step_tdvs__`); they are stripped from the user-facing input list in the UI.

Re-invocation semantics:

- The root call is looked up on the framework `TaskInstance` (definition
  version, session, session version, arguments).
- A still-active call is returned unchanged (double-dispatch protection).
- An ended call — successful or not — is never handed back by an explicit
  invocation; the next invocation is a fresh run, step tree included.
- Within one run, step calls are scoped to the root call (`__run__`), so
  retrying/resuming the same execution continues with its existing calls
  while a fresh run re-executes every step.

The facade never blocks. If you need the value inside another task, return the
call (auto-await) or use `call.get_result()`.

### Agent tools

Two LLM-facing tools share the engine:

- `workflow(action=..., ...)` is the unified management tool:
  `list`, `start`, `stop`, `show`, `result`, `validate`,
  `set_workflow_root` and `get_workflow_root` (see the tool docstring for
  arguments). It refuses to start a definition that already has an active run,
  and reads results only from ended runs. `start` runs the definition in the
  **calling session** (like `workflow_run`), so the run uses that session's
  model, routing policy, workspace and settings instead of a fresh
  `WORKFLOW_RUN` session. It also delivers a completion notice to the calling
  session: the internal `workflow_notify` task depends on the run's root call
  and posts a `SYSTEM_NOTICE` once the run ends, including when it is stopped.
  Delivery steers by default (the notice joins a live turn's history); an idle
  session gets a parked `process_turn` instead.
- `workflow_run(task=..., **inputs)` starts a definition and returns its call,
  so auto-await resolves the run in the same turn.

`workflow_run` passes the session through to `invoke_task`; it has no policy of
its own. The tools are allowlisted per agent in the manifest. `invoke_task`
itself is never resolved through `session.get_task` / `session.get_tool` — the
definition is the authorization boundary. Guardrails (filesystem, shell,
approvals) still run per call because calls go through the normal scheduler.

---

## 6. CLI

```bash
venv/bin/python manage.py workflow list
venv/bin/python manage.py workflow list --manifest-dir .agentone
venv/bin/python manage.py workflow validate
venv/bin/python manage.py workflow validate timeline/ingest_raw_files
```

The command is **offline**: it parses the local tree and never touches the
database, an install repo or a session, so it is safe in CI. It resolves step
targets from the same `workflows/` tree.

> A workflow that references definitions from another scope (e.g. a user
> workflow calling a global task) must be validated against a tree that
> contains both, or through the running app. The CLI only sees
> `--manifest-dir`.

---

## 7. Troubleshooting

| Message / symptom | Cause and fix |
|---|---|
| `definition ... not found; tried: ...` | wrong id or scope. Check `manage.py workflow list`, and that the folder is under a `workflows/` root. |
| `contains both task.md and workflow.md` | a folder holds exactly one. Delete one file. |
| `'type' must be prompt, agent or script` | missing/invalid `type` in `task.md`. |
| `no fenced YAML block with 'steps' found` | `workflow.md` needs one fenced block containing `steps:`. |
| `several fenced YAML blocks declare 'steps'` | keep exactly one steps block. |
| `must set exactly one of task, workflow, gate` | a step has two kinds or none. |
| `has unknown field(s): ...` | step fields are strict; check the spelling against [frontmatter-reference.md](frontmatter-reference.md) §3. |
| `is missing required input '...'` | the step's `inputs` omits a required input of the target. |
| `passes unknown input(s): ...` | the target does not declare that input. |
| `map expects a list, ... is str` | `map` must point at `steps.<id>.output(s)` that produces a list. |
| `... expects path but ... produces list[path]` | add a `map` step to fan out, or pass the list to a list input. |
| `'when' ... unknown reference` | `when` may only use known step/input/reserved paths. |
| `unsupported token near ...` | `when` only supports references, comparisons, `and`/`or`/`not`, parentheses and literals. |
| `'on_error: continue' is not allowed on map` | move tolerance into the task (`outputs: {ok, error}`). |
| `gate ... needs at least one action` | add `actions`. |
| `gate ... needs a title or instructions` | add one of them. |
| `workflow output ... needs 'from'` | every workflow output binds exactly one `{{ }}`. |
| `workflow output ... is T but ... produces U` | fix `from` or the declared `type`. |
| `workflow helper task '...' is not registered` | the internal `.agentone/scripts/workflows` manifest is not loaded; reload the manifests. |
| `task 'call_llm_direct' is not registered` | the LLM task is missing; a `prompt` step cannot run. |
| Run failed with `ok=false` | inspect `failed_steps` and the step result; for agent steps open the child session. |
| Gate never finishes | it is waiting at `HALTED_APPROVAL`; answer it on the run page. |
| Run stays queued after a gate answer | the session is paused; resume it. |
| Definition not visible in the UI | wrong scope, or the folder has neither definition file. |
| Cannot run a project/workspace definition | runs from those scopes are not wired up in the UI yet. |

### Debugging a run

The call tree **is** the run history. From the root call:

```text
<root>                          WORKFLOW or WORKFLOW_TASK
├── workflow_step:<id>          one per step
│   ├── <task call>             the body (one per map item)
│   │   └── workflow_parse      typed result
│   └── workflow_gate           only for gates
└── workflow_collect            workflow outputs, root result
```

`runtime.workflows.inspect.load_run(root_pk)` returns the read model used by the
run page: status, layers, steps, map items, results, outputs, gate questions.

---

## 8. Engine layout

```text
runtime/workflows/
  parser.py         # frontmatter + exactly one steps block
  definitions.py    # TaskDef / WorkflowDef / StepDef / GateDef / RetrySpec
  validate.py       # schema + graph + type validation before dispatch
  expressions.py    # restricted `when` evaluator (no eval)
  references.py     # {{ }} parsing, typed passthrough, interpolation
  types.py          # type checks, coercion, output parsing
  registry.py       # id/path -> definition; workspace -> project -> user -> global
  registration.py   # install-repo sync, tree SHA, TaskDefinition/TDV get_or_create
  dispatch.py       # invoke_task, input validation, call reuse
  execute.py        # AgentTaskRun branch for WORKFLOW_TASK / WORKFLOW
  adapters.py       # script / prompt / agent execution
  steps.py          # compiler: wrapper, map, collect, gate
  results.py        # TaskResult, skip/fail sentinels, result extraction
  gates.py          # ask_user payload + decision normalisation
  catalog.py        # definitions on disk, templates, save/validate, graph layers
  runs.py           # start / pause / resume / stop / re-run / answer gate
  inspect.py        # read model of one run
  errors.py         # DefinitionError, WorkflowValidationError
```

Helper tasks (global, internal, not LLM-callable except `workflow_run`):

```text
.agentone/scripts/workflows/
  scripts.md
  workflow.py           # unified agent tool: list/start/stop/show/result/validate/settings
  workflow_run.py       # the run-only agent tool facade
  workflow_step.py      # when, upstream-skip, dispatch, map
  workflow_parse.py     # coerce a body result into declared outputs
  workflow_collect.py   # workflow outputs, failed_steps, step_counts
  workflow_gate.py      # HALTED_APPROVAL -> decision/comment
  workflow_notify.py    # post a completion notice into the calling session
```

Core touch points:

| File | Role |
|---|---|
| `server/models/enums/task_enums.py` | `WORKFLOW_TASK`, `WORKFLOW`, `ENDED_SKIPPED` |
| `server/models/tasks/task_definition.py` | `parent_workspace`, ownership, `unique_together` |
| `server/models/tasks/agent_task_run.py` | branches into `execute_definition`, sentinel handling |
| `runtime/tasks/call_fsm.py` | `skip()` transition |
| `runtime/tasks/call_scheduler.py` | skip propagation, `__on_ref_failure__` |
| `runtime/runtime_folder.py` | per-version extraction into `var/cache/runtime/<tdv_pk>/` |
| `runtime/user_questions.py` | gate normalisation without the LLM-facing limits |
| `server/management/commands/workflow.py` | offline `list` / `validate` |
| `webui/features/flows/` | catalog, editor, run list, run page, controls, gates |

### Deliberate implementation choices

- **One parse stage per `task.md`, not per step.** A `WORKFLOW_TASK` run creates
  the body call and a `workflow_parse` call and returns the parse. The tree is
  `step → task.md → (body, parse)`.
- **`map` lives in `workflow_step`.** There is no separate `workflow_map` task.
  The wrapper creates one task call per item, each on a private instance, so
  batches never interleave.
- **Skip/failure are sentinels.** A helper returns
  `{"__workflow_skip__": true}` or `{"__workflow_fail__": "..."}`; the run branch
  strips the key and performs the transition. Helpers only return values.
- **Reference-failure policy** is `__on_ref_failure__`: `cancel` (default),
  `skip` (parse), `wait` (`workflow_collect`, so failed refs become `null`).
- **Tolerance** uses `max_subtask_error_rate=100` for `on_error: continue`.
- **A failed call keeps its result**, so `call.get_result()` returns the full
  `TaskResult` instead of `None`.

---

## 9. Tests

```bash
venv/bin/python -m pytest server/tests/test_workflows_pure.py -v
venv/bin/python -m pytest server/tests/test_workflows_execution.py -v
venv/bin/python -m pytest server/tests/test_workflows_catalog.py -v
venv/bin/python -m pytest server/tests/test_workflows_runs.py -v
venv/bin/python -m pytest server/tests/test_workflows_views.py -v
venv/bin/python -m pytest server/tests/test_workflows_tool.py -v
```

The suites cover parsing and validation, the compiler/ATC tree, skip
propagation, gates, catalog save/validate, run controls and the Flows views.
