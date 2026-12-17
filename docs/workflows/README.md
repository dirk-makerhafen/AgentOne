# Workflows and tasks

**Status:** implemented
**Audience:** anyone who writes `task.md` / `workflow.md`, runs them from the
Flows UI or an agent, or maintains the engine.

This is the working reference for the workflow layer. It replaces the design
notes in [`docs/workflow-gedanken/`](../workflow-gedanken/README.md) as the
place to *learn* the format. The implementation lives in `runtime/workflows/`
and `.agentone/scripts/workflows/`.

> **Agents creating workflows:** start with [AGENTS.md](AGENTS.md), the short
> copy-and-paste guide. Come back here for the full contract.

---

## 1. What the layer is

The workflow layer is a **thin authoring layer over the existing task engine**.
It adds no scheduler, retry loop or run database. It turns Markdown files into
the framework's normal objects:

| You write | The engine creates |
|---|---|
| `task.md` | one `TaskDefinitionVersion` (`WORKFLOW_TASK`) |
| a workflow step | one `AgentTaskCall` (`workflow_step`) |
| `workflow.md` | one `TaskDefinitionVersion` (`WORKFLOW`) and one call tree per run |
| a step's work | a `task.md` run (`prompt`, `agent` or `script`) |
| a human decision | a call parked at `HALTED_APPROVAL` |

The result is a normal `AgentTaskCall`. Returning it from a task triggers
auto-await, so nothing here blocks and nothing polls.

### Two kinds of definition

| | **Task** | **Workflow** |
|---|---|---|
| File | `task.md` | `workflow.md` |
| `type` | `prompt`, `agent`, `script` | `workflow` |
| Body | the Jinja2 prompt/instruction or the script | prose plus exactly one YAML `steps` block |
| Result | stdout / LLM answer / agent result, coerced to declared outputs | named `outputs`, each bound with `from` |
| Contains | one implementation | steps of tasks, subworkflows and gates |
| Use it for | the smallest executable unit | composition, fan-out, conditions, human decisions |

A task is data-in → data-out. A workflow is data flow between tasks. If you
need a loop or a condition, you need a workflow.

---

## 2. Quick start

### Folder layout

Definitions live under a scope's `workflows/` folder:

```text
~/.agentone/workflows/           # user scope (editable in the Flows UI)
  timeline/
    find_unlinked_raw_files/
      task.md
      get_unlinked_raw_files.py
    summary_create/
      task.md
    ingest_raw_files/
      workflow.md

<repo>/.agentone/workflows/      # global scope (read-only in the UI)
<project>/.agentone/workflows/   # project scope
<workspace>/.agentone/workflows/ # workspace scope
```

A definition folder holds **exactly one** of `task.md` or `workflow.md`.
Supporting files (scripts, JSON, templates) sit next to it. The folder is the
versioning unit: every file in it is part of the snapshot.

The definition id is the folder path below `workflows/`, for example
`timeline/summary_create`. Each segment matches `[a-z][a-z0-9_]*`; nested
domains such as `timeline/daily/ingest` are allowed.

### A task

```markdown
---
type: script
title: Find unlinked raw files
inputs:
  limit:
    type: int
    description: Maximum number of files
    default: 50
output:
  type: list[path]
  description: Raw files without a timeline entry
---
python3 "$TASK_DIR/get_unlinked_raw_files.py" "$WORKSPACE_ROOT" "$TASK_INPUT_LIMIT"
```

### A workflow

````markdown
---
type: workflow
title: Ingest raw files
description: Create and check a summary for every unlinked raw file.
inputs:
  limit:
    type: int
    description: Maximum number of raw files
    default: 50
outputs:
  summaries:
    type: list[path]
    description: Created timeline files
    from: "{{ steps.create.output }}"
---

# Ingest

Finds unlinked raw files, creates one summary per file, then verifies them.

```yaml
steps:
  - id: find
    task: timeline/find_unlinked_raw_files
    inputs:
      limit: "{{ inputs.limit }}"

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"

  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"
    as: summary
    inputs:
      timeline_item: "{{ summary }}"
```
````

### Running it

Three entry points, same engine:

| From | How |
|---|---|
| Flows UI | `/app/flows` → definition → **Run**, or start a run from the list |
| An agent | the `workflow_run` tool: `workflow_run(task="timeline/ingest_raw_files", limit=10)`, or the unified `workflow` tool for list/start/stop/show/result/validate/settings |
| Python | `invoke_task("timeline/ingest_raw_files", session=session, limit=10)` |

`invoke_task` never blocks. It returns an `AgentTaskCall`; the UI, auto-await or
`call.get_result()` resolves it.

### Authoring step by step

1. **Decide the shape.** One unit of work → `task.md`. Several connected units,
   a loop, a condition or a human decision → `workflow.md`.
2. **Create the folder** under the user scope, e.g.
   `~/.agentone/workflows/timeline/ingest_raw_files/`, or use
   `/app/flows/definitions/new` to start from a template.
3. **Write the tasks first.** Each task declares its inputs, its outputs and
   exactly one implementation. Keep supporting scripts next to `task.md`.
4. **Write the workflow.** Declare workflow inputs and outputs, then one fenced
   `steps` block. Connect steps by referencing outputs; do not describe order
   in prose.
5. **Validate offline**:
   `venv/bin/python manage.py workflow validate <id>`.
6. **Run it** from the Flows UI, with `workflow_run`, or with
   `workflow(action="start", ...)`, then inspect the run page: status, graph,
   steps, map items, gate cards and outputs.
7. **Iterate safely.** Saving an edit creates a new definition version; runs
   already in flight keep their snapshot.

---

## 3. Where definitions live and how they resolve

Scopes are searched **most specific first**:

1. workspace (`<workspace>/.agentone/workflows/`)
2. project (`<project>/.agentone/workflows/`)
3. user (`~/.agentone/workflows/`)
4. global (`<repo>/.agentone/workflows/`)

The first scope that contains the id wins. Project and workspace rows may
override the folder with a `workflow_dir` setting (absolute, or relative to the
scope's working folder); a workspace without its own value inherits its
project's.

The Flows UI catalog lists **global first, then user, then projects and
workspaces**. Only the **user** scope is editable from the UI; global,
project and workspace definitions are read-only there. Runs started from the UI
must come from the user or global scope.

---

## 4. Invocation and re-invocation

### `invoke_task`

```python
call = invoke_task(
    "timeline/ingest_raw_files",   # id, or a path to the folder / task.md / workflow.md
    session=session,               # required, no default
    limit=10,                      # declared inputs as plain keyword arguments
)
```

- `workspace_root` is optional; it defaults to the session workspace.
- Inputs are validated and coerced before dispatch.
- Unknown inputs, missing required inputs and type mismatches are authoring
  errors and are raised before any call exists.

### Re-invocation and reuse

An explicit `invoke_task` is a request to run the definition, so it never
hands back an already-ended call: once a previous run has ended (successfully
or not), the next invocation creates and dispatches a fresh run — including
its whole step tree. This is what makes "run it again" from a chat session
(or cron) actually re-execute instead of returning the last result.

While a call is still **active**, a repeated dispatch of the same request
returns the same call, so a double-click or retried dispatch stays idempotent.

Inside one run, step calls are scoped to that run's root call: retrying or
resuming the *same* execution reuses its existing wrapper/body calls instead
of repeating side effects, while a fresh run gets fresh calls throughout.

Explicit replay/force options belong to the UI, not to the definition.

---

## 5. The result

Every run ends with a `TaskResult` (also stored as JSON-safe `result_json`):

```python
@dataclass
class TaskResult:
    task: str
    type: str
    ok: bool
    outputs: dict[str, Any]
    stdout: str
    stderr: str
    error: str | None
    failed_steps: list[str]       # workflows only
    step_counts: dict[str, int]   # workflows only
    duration_s: float

    @property
    def output(self) -> Any: ...  # outputs["result"] for a single-output task
```

| Field | Meaning |
|---|---|
| `outputs` | always a dict. With `output:` the only key is `result`; without an output it is empty. |
| `output` | convenience for the single `output:` form (or a workflow with exactly one output). |
| `stdout` / `stderr` | script streams; for `prompt`/`agent`, `stdout` holds the raw answer. |
| `failed_steps` | workflow step ids that failed, including tolerated (`on_error: continue`) ones. |
| `step_counts` | `succeeded`, `failed`, `skipped`, `cancelled`, one per step. |
| `ok` | `False` when the run failed. Tolerated failures keep it `True`. |

Workflow outputs that reference a skipped, failed or cancelled branch are
present with value `null` — the shape never changes. `failed_steps` explains
what is missing.

---

## 6. Step states

The UI shows a simplification of the framework states:

| Display | `AgentTaskCall` status detail |
|---|---|
| `pending` | `NEW`, `WAITING_DEPENDENCY` |
| `queued` | `WAITING_QUEUE`, `ACTIVE_QUEUED`, `WAITING_RATELIMIT`, `WAITING_RETRY` |
| `running` | `ACTIVE_RUNNING`, `WAITING_SUBTASKS_OR_HOOKS` |
| `waiting` | `HALTED_APPROVAL` (a gate) |
| `paused` | `HALTED_PAUSED` |
| `done` | `ENDED_SUCCESS` |
| `skipped` | `ENDED_SKIPPED` |
| `failed` | `ENDED_FAILURE_EXCEPTION`, `ENDED_FAILURE_LOGIC` |
| `stopped` | `ENDED_CANCELLED`, `ENDED_STOPPED` |

- `skipped` is its own terminal state: not retried and not a failure.
- `cancelled`/`stopped` means *should have run but was aborted* — the state of
  dependents whose prerequisite failed or was stopped.
- A user stop ends the root as `ENDED_STOPPED` first, then cancels the subtree,
  so a stop reads as stopped, not as a failure.

---

## 7. CLI

Offline validation is safe in CI: it parses the local `workflows/` tree and
never touches the database, a session or an install repo.

```bash
venv/bin/python manage.py workflow list
venv/bin/python manage.py workflow list --manifest-dir /path/to/.agentone
venv/bin/python manage.py workflow validate
venv/bin/python manage.py workflow validate timeline/ingest_raw_files
```

`validate` resolves target definitions from the same `workflows/` tree and
exits non-zero when any definition fails.

---

## 8. What v1 does not do

- nested `map` (use subworkflows),
- join modes other than "wait for all" (`any`, `n_of_m`),
- a workflow-wide concurrency budget (only per-step `concurrency`),
- triggers/schedules (the framework owns cron),
- a dedicated gate card (gates reuse the question card),
- `assignee`, roles and deadlines,
- a version-pinning UI (definitions are frozen per run anyway),
- result correction for `prompt`/`script` tasks (`corrections:` is agent-only;
  those repeat via step `retry`).

These extend the same model without changing the format.

---

## 9. Document map

| Document | Contents |
|---|---|
| [AGENTS.md](AGENTS.md) | short guide for agents: where to put files, minimal templates, rules, how to start |
| [task-format.md](task-format.md) | `task.md` end to end: types, inputs, outputs, scripts, prompts, agents |
| [workflow-format.md](workflow-format.md) | `workflow.md` end to end: steps, `map`, `when`, `needs`, retry, gates, subworkflows |
| [frontmatter-reference.md](frontmatter-reference.md) | every field in one place, plus types, references and result shape |
| [operations.md](operations.md) | Flows UI, run lifecycle, sessions, versioning, troubleshooting, engine internals |

### Authoring checklist

- [ ] The folder contains exactly one of `task.md` / `workflow.md`.
- [ ] The id matches `[a-z][a-z0-9_]*` per `/`-separated segment.
- [ ] Every input/output has a `type` (and a `description` for the UI).
- [ ] `task.md`: exactly one implementation (`prompt`, `agent` or `script`).
- [ ] `task.md`: `output` **or** `outputs`, never both.
- [ ] `workflow.md`: exactly one fenced YAML block with `steps`.
- [ ] Step ids are unique and `[a-z][a-z0-9_]*`.
- [ ] Every `{{ }}` reference points at an input, an existing step, a `map`
      element or a reserved name.
- [ ] `map` has `as`; `concurrency` only with `map`; `on_error: continue`
      never on a `map` step.
- [ ] Gates have at least one action and a `title` or `instructions`.
- [ ] `venv/bin/python manage.py workflow validate <id>` passes.
