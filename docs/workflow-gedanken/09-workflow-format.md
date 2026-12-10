---
type: concept
status: draft
updated: 2026-12-10
tags: [workflow, format, markdown, yaml, promises, draft]
---

# Workflow Format — `workflow.md`

> **Current authoring guide:** [docs/workflows/workflow-format.md](../workflows/workflow-format.md).
> This file is the design note.

> **Status: implemented.** The engine lives in `runtime/workflows/` and the
> helper tasks in `.agentone/scripts/workflows/`. This file is the format
> contract; the implementation notes are in `README.md` §17.

## 1. Goal

A **workflow** is a directed graph of task calls. It only describes:

- which steps exist,
- how they are connected through inputs and outputs,
- which results the workflow exposes.

The domain work lives in the tasks. A workflow is data flow, not a program.

## 2. File and structure

```text
workflows/
  timeline/
    ingest_raw_files/
      workflow.md
    summary_create/
      task.md
```

- `workflow.md` consists of frontmatter and body.
- Frontmatter: metadata, inputs and outputs.
- Body: prose and **exactly one** YAML block with `steps` and optional
  `defaults` (see §6).
- A folder contains `task.md` **or** `workflow.md`, not both.
- The workflow id is `<domain>/<name>`, e.g. `timeline/ingest_raw_files`.
  The id grammar is in `08-task-format.md` §2 and is identical for both
  definition types.

The body is deliberately Markdown: the file stays readable in Obsidian, the
description sits next to the graph, and the GUI can edit the YAML block as a
form.

### Why a list and not a map?

`steps` is an ordered list with `id`, not a mapping keyed by id.

- YAML sequences are explicitly ordered; mappings are not, per spec.
- Duplicate `id`s are visible and validatable. Duplicate mapping keys are
  invalid YAML but some loaders silently overwrite them.
- The GUI naturally edits an array of nodes.
- Groups or nested blocks can later be added as further list entries.
- Execution order still comes from the references; the list order is for
  humans, error messages and the GUI.

## 3. Example: raw → timeline

Frontmatter:

```yaml
---
type: workflow
title: Turn raw files into timeline entries
description: Creates and checks summaries for unlinked raw files.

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
```

Body:

````markdown
# Process raw files

Finds unlinked raw files, creates one summary per file and checks them
afterwards.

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

  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"
```
````

The four steps:

| Step | Kind | Meaning |
|---|---|---|
| `find` | task | returns a list of unlinked raw files |
| `create` | fan-out | one summary per file |
| `verify` | fan-out | one check per summary |
| `report` | join | one report over all checks |

## 4. References are promises

The runtime model is the framework's: every reference to a step output is a
future. The scheduler starts a step only when all its references are
resolved.

```python
call = llm_query_tool.delay(messages=msgs)
summary = process_summary_task.delay(
    raw_path=path,
    summary_result=call,
)
```

becomes:

```yaml
steps:
  - id: call
    task: llm/query
    inputs:
      messages: "{{ inputs.messages }}"

  - id: process
    task: timeline/process_summary
    inputs:
      raw_path: "{{ inputs.path }}"
      summary_result: "{{ steps.call.output }}"
```

There is no `.delay()`. The reference itself creates the edge:

- `process` waits for `call`.
- Independent steps run in parallel.
- A step with two references waits for both.

### Syntax

| Reference | Meaning |
|---|---|
| `{{ inputs.name }}` | workflow input |
| `{{ steps.id.output }}` | the single output of a step |
| `{{ steps.id.outputs.name }}` | a named output of a step |
| `{{ var }}` | element of a `map` loop |
| `{{ workspace_root }}` | absolute path to the workspace root |
| `{{ workflow_dir }}` | absolute path to the workflow folder |
| `{{ workflow_id }}` | e.g. `timeline/ingest_raw_files` |

The reserved names are fully defined in `08-task-format.md` §5. They are not
declared and must not appear as inputs.

A literal `{{` is written `\{{`. This applies wherever `{{ }}` is rendered,
including gate texts.

### Types are preserved

If a reference stands **alone** in a value, its type is kept:

```yaml
inputs:
  files: "{{ steps.find.output }}"      # stays list[path]
```

If it sits inside a larger text, it is interpolated:

```yaml
inputs:
  label: "File {{ raw_file }}"
```

### Expressions in `when`

Only `when` knows comparisons. The value is a `{{ ... }}` expression that
evaluates to a boolean:

```yaml
when: "{{ steps.check.outputs.status == 'ok' }}"
```

Allowed are:

- references as above,
- `==`, `!=`, `<`, `<=`, `>`, `>=`,
- `and`, `or`, `not` and parentheses,
- literals: strings, numbers, `true`, `false`, `null`.

Arithmetic, function calls and assignments are not allowed. If you need
more, do it in a task.

`when` on a `map` step is evaluated **once before the fan-out** and must not
reference the element (`as`). Per element is the task's decision.

## 5. Fan-out and join

`map` expects a list. The step runs once per element. That is the declarative
form of `map(lambda raw_file: summary_create(raw_file=raw_file), files)`.

```yaml
  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 4
    inputs:
      raw_file: "{{ raw_file }}"
```

- `as` is required and names the element (the parameter of the map function).
- `concurrency` is optional and controls how many runs may be active at the
  same time (see below).
- The step output becomes a list:
  - if the task declares `output: path`, `steps.create.output` has type
    `list[path]`.
  - if it declares `outputs: {issues: list[str]}`, then
    `steps.create.outputs.issues` has type `list[list[str]]`.
- `map` may point at `steps.<id>.output` or `steps.<id>.outputs.<name>`; the
  referenced value must be a list.
- A step with several outputs has no `output`. There the name must always be
  given.
- An empty list starts zero runs; the output is an empty list.
- The result list follows the **input order**, not the completion order:
  `output[i]` belongs to `input[i]`.
- The list is only complete when **all** runs are done. The following step
  therefore waits for the whole batch. That is a barrier join, not
  streaming.

That is why the field is called `map` and not `for_each`: an ordered result
emerges that can be joined downstream. `for_each` would suggest a pure
side-effect loop without a return value.

### Order and parallelism

The input list is the binding order. It applies to the *admission* of runs
**and** to the result list, regardless of when individual runs finish.

`concurrency` is an integer ≥ 1 and only valid on `map`:

| Value | Meaning |
|---|---|
| `1` (default) | strictly sequential; run `i+1` starts only after `i` is done |
| `N > 1` | at most `N` runs at a time; admission follows input order |
| absent | same as `1` |

```yaml
  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 4
```

- With `N > 1`, runs may overlap. Admission still follows input order: no
  run is started before all earlier ones have been started. Completion order
  is free, so the scheduler cannot promise that run `i` finishes before
  `i+1` starts.
- The result list is always `output[i]` to `input[i]`.
- A barrier join waits for all runs, no matter how many ran in parallel.
- `retry` applies per run, not to the whole batch.
- If a run fails, the `map` step fails and has no output. That is the loop
  rule: a loop that raises does not return a half-filled list. Runs already
  in flight may finish; their results are discarded.
- Per-element tolerance is a data decision: let the task return
  `outputs: {ok, error}` and evaluate it in the next step.
- `on_error: continue` is **not** allowed on a `map` step. Item tolerance is
  the task's job; a second policy layer would make the result ambiguous.
- Each `map` step gets its own task instance. That way two `map` steps on the
  same task do not overlap.
- There is no boolean `parallel`. `concurrency: 1` is the off switch,
  `concurrency: N` adds the limit.

### Join

A step that consumes a list as a list runs once and waits for all elements:

```yaml
  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"   # list[str] → one run
```

A step that expects a single element needs `map`:

```yaml
  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"    # list[path] → N runs
    as: summary
    inputs:
      timeline_item: "{{ summary }}"
```

Passing a `list[path]` to a `path` input is a type error. There is no
implicit fan-out magic.

v1 always waits for **all** elements. Other join modes (`any`, `n_of_m`)
come later.

### Order without data flow

`needs` creates an edge without passing a value:

```yaml
  - id: sync
    task: accounting/sync_timeline
    needs: [create]
```

That is for steps that must run after another one but do not need its
output. Pure data flow would not create an edge there.

### Nesting: subworkflows

One `map` level covers most cases. If you need two levels, the inner loop
becomes a subworkflow. Example: process several raw files per day.

`workflows/timeline/day_ingest/workflow.md`:

```yaml
inputs:
  day:
    type: str

outputs:
  summaries:
    type: list[path]
    from: "{{ steps.create.output }}"

steps:
  - id: find
    task: timeline/find_raw_files
    inputs:
      day: "{{ inputs.day }}"

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
```

Parent workflow:

```yaml
steps:
  - id: days
    workflow: timeline/day_ingest
    map: "{{ inputs.days }}"
    as: day
    inputs:
      day: "{{ day }}"
```

The outer `map` starts one subworkflow run per day; inside, the inner `map`
runs per file. A subworkflow step has `outputs` (the named outputs of the
subworkflow). `steps.<id>.output` only exists if the subworkflow declares
exactly one output. Advantages:

- The scope stays clear: `day` applies outside, `raw_file` inside.
- The GUI can look into every subworkflow run.
- The day workflow is reusable.

The price: an extra file, and the output is nested
(`steps.days.outputs.summaries` is `list[list[path]]`). If you need a flat
list, a `flatten` step or option comes later.

The alternative would be a `steps` list inside a `map` step. That saves a
file but makes scoping, ids, error messages and the GUI much more complex.
For v1, subworkflows are enough.

## 6. Steps

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | unique in the workflow; `[a-z][a-z0-9_]*` |
| `task` | one of three | task id |
| `workflow` | one of three | subworkflow id |
| `gate` | one of three | human review step |
| `inputs` | no | map of literals and references |
| `map` | no | reference to a list |
| `as` | with `map` | name of the element |
| `concurrency` | no | `map` only; integer ≥ 1, default 1 |
| `needs` | no | list of step ids |
| `when` | no | boolean expression |
| `retry` | no | attempts and delay |
| `on_error` | no | `fail` / `continue` |
| `timeout` | no | seconds; overrides the task's `timeout` |

`task`, `workflow` and `gate` are mutually exclusive.

`map`, `as` and `concurrency` only apply to `task` and `workflow`.
`retry` and `on_error` also only apply to `task` and `workflow`; a gate is
not retried and `on_error` cannot skip it. `when` is allowed on all three
kinds.

`timeout` applies to `task` and `workflow`. On a `map` step it applies per
item run. It is the only place where a workflow can give a step more (or
less) time than its `task.md` default.

Retry on a `workflow` step is allowed. Retrying a whole subworkflow can
repeat side effects; that is the author's call, not a restriction.

A subworkflow uses the same input/output syntax:

```yaml
  - id: day
    workflow: timeline/day_summary
    inputs:
      date: "{{ item.date }}"
```

### Workflow defaults

`defaults` lives in the same YAML block as `steps`, not in the frontmatter.
It applies to all steps; a step can override it. Only `retry` and
`on_error` are allowed inside:

```yaml
defaults:
  retry:
    attempts: 2
    delay: 10
  on_error: fail

steps:
  - id: sync
    task: accounting/sync_timeline
    retry:
      attempts: 3
    on_error: continue
```

- `retry.attempts` is the total number of attempts including the first.
  Default is `1` (no retry).
- `retry.delay` is seconds between attempts. Default is `0`.
- `attempts: 1` disables retry even when `defaults` specifies one.
- `on_error: fail` lets the workflow fail (default).
- `on_error: continue` marks the step as failed but lets the workflow
  continue. Dependent steps that need its outputs are skipped.

## 7. Inputs and outputs

### Inputs

`inputs` works like tasks: a map, every entry with `type`, `description` and
optional `default`. Types, required/default rules and reserved names are in
`08-task-format.md` §5; for workflows `workspace_root`, `workflow_dir` and
`workflow_id` apply.

### Outputs

A workflow always has **named** outputs. There is no stdout from which a
single value could be read. Every output binds a reference:

```yaml
outputs:
  summaries:
    type: list[path]
    description: Created timeline files
    from: "{{ steps.create.output }}"
```

- `type` and `description` as with tasks.
- `from` is required and must match the type.
- `from` may also point at `inputs.*`.
- Without `outputs` the workflow returns an empty result.

A workflow with a single output still uses `outputs`:

```yaml
outputs:
  summary:
    type: path
    from: "{{ steps.create.output }}"
```

If `from` references a skipped or failed step, the key is present with value
`null`. Declared outputs are never missing, so a consumer always sees the
same shape; `null` is the only exception to the declared type and only
occurs for skipped or failed branches. A failed run still returns this
result: `ok` is false and `failed_steps` names the step.

## 8. Execution and errors

Before dispatch the runner checks:

- every `id` is unique,
- exactly one of `task`, `workflow` or `gate` is set,
- all references point at existing steps or inputs,
- the graph is acyclic,
- `map` has `as`,
- `concurrency` is an integer ≥ 1 and only set with `map`,
- `timeout` is an integer ≥ 1,
- `when` is a boolean expression,
- a gate has at least one action and unique action ids,
- the types match,
- every workflow output's `from` is valid,
- every `task` and `workflow` id resolves; the passed inputs exist and match
  the declared types,
- `on_error: continue` is not on a `map` step,
- a gate has neither `retry` nor `on_error` nor `map`.

At run time:

- A step starts as soon as all references and `needs` are satisfied.
- Independent steps run in parallel.
- `map` admits its runs in input order and at most `concurrency` at a time.
  Results stay in input order. One failed run fails the step.
- If `when` is false, the step ends `skipped`. Its outputs are `null`;
  dependent steps are skipped.
- `retry` repeats a failed step up to `attempts` times before it counts as
  finally failed.
- If a step fails, its dependents do not start; they end `cancelled`.
  Independent branches keep running.
- With `on_error: continue` the workflow does not fail because of that step.
  Its outputs are still `null`, and it appears in the result's
  `failed_steps`.
- The workflow ends `failed` if a step without `on_error: continue` failed.
  Its result is still returned, with `null` for outputs that reference the
  failed step, so the failure is visible instead of the run disappearing.
- There is no rollback. Written artifacts stay; cleaning up is a separate
  task or a later run.

The visible states are a simplification of the framework states:

| Display | Framework (`AgentTaskCall`) |
|---|---|
| `queued` | `WAITING_QUEUE` / `ACTIVE_QUEUED` |
| `running` | `ACTIVE_RUNNING` |
| `waiting` | `WAITING_DEPENDENCY`, `WAITING_SUBTASKS_OR_HOOKS`, `WAITING_RATELIMIT` |
| `waiting` (gate) | `HALTED_APPROVAL` |
| `succeeded` | `ENDED_SUCCESS` |
| `failed` | `ENDED_FAILURE_EXCEPTION` / `ENDED_FAILURE_LOGIC` |
| `skipped` | `ENDED_SKIPPED` |
| `cancelled` | `ENDED_CANCELLED` / `ENDED_STOPPED` |

`skipped` is its own terminal state: not retried and not a failure.
`cancelled` means "should have run but was aborted" — the state of dependents
whose prerequisite failed or was stopped.

The result also carries `step_counts` (`succeeded`, `failed`, `skipped`,
`cancelled`, one per step) and `failed_steps` (failed step ids, including
tolerated ones). `ok` stays `True` when the only failures were tolerated.

### Human gates

A gate is **always a human**. A check by an LLM is not a gate but a normal
task of type `prompt` or `agent`. It returns a result and `when` decides what
happens next. That needs no new syntax:

```yaml
steps:
  - id: process
    task: accounting/process_entry

  - id: check
    task: accounting/check_entry
    inputs:
      entry: "{{ steps.process.output }}"

  - id: book
    task: accounting/book_entry
    needs: [check]
    when: "{{ steps.check.outputs.decision == 'approve' }}"
```

`check_entry` is an ordinary task with `outputs.decision` (e.g.
`outputs: {decision: {type: str}}`). The check is therefore automatable,
loggable and repeatable. An `enum` for `decision` is only part of validation
later; v1 compares the string.

A gate, by contrast, parks the run at `HALTED_APPROVAL` until a human
decides. The actions are freely definable; there is no fixed
`approve`/`reject`:

```yaml
steps:
  - id: process
    task: accounting/process_entry
    inputs:
      entry: "{{ inputs.entry }}"

  - id: review
    gate:
      title: "Review receipt {{ inputs.partner }}"
      instructions: |
        Check amount, partner and receipt.
        Amount: {{ inputs.amount }}
      allow_free_text: false
      actions:
        - id: approve
          label: "Approve"
          description: "Books {{ inputs.amount }} to {{ inputs.partner }}."
        - id: reject
          label: "Reject"
          description: "Returns the receipt."
        - id: clarify
          label: "Ask back"
          description: "Asks {{ inputs.partner }}."
    inputs:
      partner: "{{ steps.process.outputs.partner }}"
      amount: "{{ steps.process.outputs.amount }}"

  - id: book
    task: accounting/book_entry
    needs: [review]
    when: "{{ steps.review.outputs.decision == 'approve' }}"
    inputs:
      entry: "{{ steps.process.output }}"
```

- The run parks at `HALTED_APPROVAL` until a human picks an action.
- `actions` is an ordered list. Every action becomes a button, in that order.
- `id` is required and unique; it is also the value of `decision`.
- `label` is the button text, `description` an optional explanation below it
  or in the confirmation dialog.
- `actions` must have at least one entry; the definition has no fixed upper
  limit (the UI shows the buttons stacked).
- `allow_free_text` is optional and defaults to `false`. `true` adds a
  free-text field next to the actions. A free-text answer sets
  `decision: null` and puts the text into `comment`, so `when` comparisons
  against an action id are simply false and the branch is skipped unless the
  workflow handles `null` explicitly.
- A gate implicitly has the outputs `decision` (`str` or `null`, the id of
  the chosen action) and `comment` (`str`, may be empty), reachable as
  `steps.<id>.outputs.decision` and `steps.<id>.outputs.comment`. There is no
  `output`.
- `title` is free text for the card and **not** a 12-character header.
- `title`, `instructions`, `label` and `description` may contain `{{ }}`.
  They are rendered against the **gate's inputs**.
- The gate's inputs are resolved first in the workflow scope
  (`{{ steps.process.outputs.partner }}`); afterwards they are available in
  the gate text as `{{ inputs.partner }}`.
- `assignee`, roles, deadlines and further actions come later.
- A gate has an `id` and counts as a step in the graph.

That also allows more complex questions: several options with their own
texts, and the description shows the concrete values of the case.

The `ask_user` tool gets the same switch (`allow_free_text`, default `true`
to keep its current behaviour). The gate normalizer passes `false` unless the
gate opts in.

## 9. Task or workflow?

| | Task | Workflow |
|---|---|---|
| File | `task.md` | `workflow.md` |
| `type` | `prompt`, `agent`, `script` | `workflow` |
| Body | prompt, instruction or shell | prose plus YAML block |
| Result | stdout, LLM answer or agent result | `outputs` with `from` |
| Calls | — | tasks and subworkflows |
| GUI | form for inputs/outputs | graph of steps and edges |

A workflow is therefore the composition; a task stays the smallest executable
unit.

### One API for both

There is no second entry point. `invoke_task` accepts a task or workflow id
and resolves it against `workflows/`:

```python
call = invoke_task(
    "timeline/ingest_raw_files",
    session=session,
    limit=10,
)
```

The difference is only the file: `task.md` runs a task, `workflow.md` starts
a run with several steps. The call always returns an `AgentTaskCall`; its
result is a `TaskResult` with `outputs`. That way a workflow can call another
workflow exactly like a task, and the caller does not have to distinguish the
two forms.

Calling the same definition again with the same session and inputs returns
the existing run while it is active or after it succeeded, so a retried
dispatch resumes instead of duplicating side effects. Replay/force options
belong to the UI.

## 10. What v1 cannot do

- nested `map` loops (use subworkflows),
- join modes other than "wait for all" (`any`, `n_of_m`),
- pinning in the GUI — definitions are frozen per run anyway,
- triggers, schedules and run storage (the framework's job),
- a workflow-wide concurrency budget; `concurrency` is per step.

These points come later without changing the core model.

## 11. Decisions

| Question | Decision |
|---|---|
| `when` | comparisons too, `and`/`or`/`not`, literals |
| `when` on `map` | once before fan-out, without `as` |
| `retry` / `on_error` | per step and as a workflow default (`defaults`) |
| `defaults` | inside the `steps` block, only `retry` and `on_error` |
| `needs` | stays for ordering without data flow; `__needs__` argument key |
| nesting | v1 via subworkflows; real nested `map`s later |
| join | always wait for all; `any`/`n_of_m` later |
| order | `map` admits and returns in input order |
| parallelism | `concurrency`, default 1; no boolean `parallel` |
| failed `map` item | one failed run fails the step; tolerance belongs in the task |
| `on_error` on `map` | not allowed; item tolerance is built in |
| step timeout | optional `timeout` per step, per item on `map` |
| retry on `workflow` | allowed; duplicate side effects are the author's call |
| gates | freely definable actions with `id`, `label`, `description` |
| gate state | `HALTED_APPROVAL`, like `ask_user` |
| gate outputs | implicitly `decision` and `comment` |
| gate free text | `allow_free_text`, default `false`; text → `decision: null` |
| gate upper bound | no fixed limit in the definition; the UI decides |
| skipped steps | own terminal state `ENDED_SKIPPED` |
| skipped output | key present with `null` |
| failed dependents | `cancelled` |
| versioning | install-repo tree SHA plus runtime snapshot per run (v1); pinning UI later |
| re-invocation | reuses the existing run for the same session and inputs |
| triggers | belong to the framework, not `workflow.md` |
| run storage | belongs to the framework |
| API | one `invoke_task` for tasks and workflows |

## 12. Example: a loop becomes `map`

The classic case is a loop over files:

```text
files = get_unlinked_raw_files
for f in files:
    summary_create
    summary_doublecheck
```

As a workflow, the full example is in §3: `find` returns the list, `map`
turns the loop into one step, and `verify` waits on `create` through its
reference. `for f in files` becomes `map`, the two calls in the loop body
become two steps.
