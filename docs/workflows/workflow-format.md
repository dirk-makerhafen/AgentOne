# Workflow format — `workflow.md`

**Scope:** the complete authoring contract for a `workflow.md` definition.
Tasks are in [task-format.md](task-format.md); a one-page field list is in
[frontmatter-reference.md](frontmatter-reference.md).

---

## 1. What a workflow is

A workflow is a **directed graph of task calls**. It describes only:

- which steps exist,
- how they are connected through inputs and outputs,
- which results the workflow exposes.

The domain work lives in tasks. A workflow is data flow, not a program: no
imperative statements, no assignments, no arithmetic.

```text
task.md     = the smallest executable unit
workflow.md = composition of tasks (and subworkflows) with fan-out, conditions
              and human decisions
```

---

## 2. File and structure

```text
workflows/
  timeline/
    ingest_raw_files/
      workflow.md
    summary_create/
      task.md
```

- `workflow.md` consists of **frontmatter** and a **body**.
- Frontmatter: metadata, inputs and outputs.
- Body: prose plus **exactly one** fenced YAML block containing `steps` and
  optional `defaults`.
- A folder contains `task.md` **or** `workflow.md`, not both.
- The id is `<domain>/<name>`, e.g. `timeline/ingest_raw_files`, with the same
  grammar as tasks (`[a-z][a-z0-9_]*` per segment, nesting allowed).

The body stays Markdown on purpose: the file is readable in Obsidian, the
description sits next to the graph, and the GUI can edit the YAML block as a
form. Other fenced blocks in the body are ignored — unless they also contain a
top-level `steps` key, which counts as a second steps block and is an error.

### Why `steps` is a list, not a map

- YAML sequences are explicitly ordered; mappings are not.
- Duplicate ids are visible and validatable.
- The GUI naturally edits an array of nodes.
- Execution order still comes from references and `needs`; list order is for
  humans, error messages and the GUI.

---

## 3. A complete example

````markdown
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
    concurrency: 4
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

| Step | Kind | Meaning |
|---|---|---|
| `find` | task | returns a list of unlinked raw files |
| `create` | fan-out | one summary per file |
| `verify` | fan-out | one check per summary |
| `report` | join | one report over all checks |

---

## 4. References are promises

There is no `.delay()`. A reference to a step output creates the edge; the
scheduler starts the step only when all its references are resolved.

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

- `process` waits for `call`.
- Independent steps run in parallel.
- A step with two references waits for both.

### Reference syntax

| Reference | Meaning |
|---|---|
| `{{ inputs.name }}` | workflow input |
| `{{ steps.id.output }}` | the single output of a step |
| `{{ steps.id.outputs.name }}` | a named output of a step |
| `{{ var }}` | element of a `map` loop |
| `{{ workspace_root }}` | absolute path to the workspace root |
| `{{ workflow_dir }}` | absolute path to the workflow folder |
| `{{ workflow_id }}` | the workflow id |

Reserved names are not declared and must not appear as inputs. A literal `{{`
in a workflow value or gate text is written `\{{`. Task bodies are Jinja2
templates with their own rules; there literal template syntax uses
`{% raw %}{{ ... }}{% endraw %}`.

> `steps.<id>.output` means the target's single unnamed `output:`. For named
> outputs — even a single named output — use `steps.<id>.outputs.<name>`.

### Types are preserved

If a reference stands **alone** in a value, its type is kept:

```yaml
inputs:
  files: "{{ steps.find.output }}"      # stays list[path]
```

If it sits inside larger text, it is interpolated as text:

```yaml
inputs:
  label: "File {{ raw_file }}"
```

Interpolation is only allowed for `str`, `path` and `json` inputs (and gate
texts). Non-text inputs must receive a single reference or a literal.

### Expressions in `when`

Only `when` understands comparisons. Its value is a `{{ ... }}` expression
evaluated like Python: the result is tested for truthiness (an empty string,
`0`, `null`, an empty list/dict are false; everything else is true). `and`
and `or` short-circuit and return one of their operands:

```yaml
when: "{{ steps.check.outputs.status == 'ok' }}"
when: "{{ inputs.beleg_file }}"
```

Allowed:

- references as above,
- `==`, `!=`, `<`, `<=`, `>`, `>=` (including chained comparisons),
- `and`, `or`, `not` and parentheses,
- literals: strings, numbers, `true`, `false`, `null`.

Arithmetic, function calls, indexing and assignment are rejected. If you need
more, do it in a task.

---

## 5. Inputs and outputs

### Inputs

`inputs` works exactly like tasks: a map, every entry with `type`, optional
`description`, `required` and `default`. Types and rules are in
[task-format.md](task-format.md) §5. Workflows reserve `workspace_root`,
`workflow_dir` and `workflow_id`.

### Outputs

A workflow always has **named** outputs. There is no stdout from which a single
value could be read. Every output binds a reference:

```yaml
outputs:
  summaries:
    type: list[path]
    description: Created timeline files
    from: "{{ steps.create.output }}"
```

- `type` and `description` as with tasks.
- `from` is **required** and must be exactly one `{{ }}` expression matching
  the type.
- `from` may point at `steps.*` or `inputs.*`.
- Without `outputs` the workflow returns an empty result.
- A single output still uses the `outputs` map (there is no `output:` in
  workflows).

If `from` references a skipped, failed or cancelled step, the key is present
with value `null`. Declared outputs are never missing, so a consumer always
sees the same shape. A failed run still returns this result: `ok` is false and
`failed_steps` names the step.

---

## 6. Steps

Every entry in `steps` has exactly one kind: `task`, `workflow` or `gate`.

| Field | Required | Meaning |
|---|---|---|
| `id` | **yes** | unique in the workflow; `[a-z][a-z0-9_]*` |
| `task` | one of three | task definition id |
| `workflow` | one of three | subworkflow definition id |
| `gate` | one of three | human decision step |
| `inputs` | no | map of literals and references |
| `map` | no | one reference to a list |
| `as` | with `map` | name of the element |
| `concurrency` | no | `map` only; integer ≥ 1, default 1 |
| `needs` | no | list of step ids (ordering without data) |
| `when` | no | truthiness expression (Python semantics) |
| `retry` | no | `{attempts, delay}` |
| `on_error` | no | `fail` (default) / `continue` |
| `timeout` | no | seconds; overrides the task's timeout (`0` = no timeout) |

`task`, `workflow` and `gate` are mutually exclusive. Unknown fields are a
validation error.

Restrictions by kind:

| Field | `task` | `workflow` | `gate` |
|---|---|---|---|
| `inputs` | ✓ | ✓ | ✓ |
| `map` / `as` | ✓ | ✓ | — |
| `concurrency` | ✓ | ✓ | — |
| `needs` | ✓ | ✓ | ✓ |
| `when` | ✓ | ✓ | ✓ |
| `retry` | ✓ | ✓ | — |
| `on_error` | ✓ | ✓ | — |
| `timeout` | ✓ | ✓ | — |

A gate is a human decision; it is never retried and cannot be skipped by
`on_error`. `when: false` ends it `skipped`.

### Step output references

After validation every step exposes:

| Target declares | `steps.<id>.output` | `steps.<id>.outputs.<name>` |
|---|---|---|
| `output: T` | `T` | — |
| `outputs: {a: T, b: U}` | — | `a`, `b` |
| workflow with one output | that type | that name |
| gate | — | `decision`, `comment` |
| `map` step | `list[T]` | `list[U]` for each named output |

`map` doubles the type: a task with `output: path` produces `list[path]`; a
task with `outputs: {issues: list[str]}` produces `list[list[str]]` for
`outputs.issues`.

---

## 7. Fan-out (`map`) and join

`map` expects a list. The step runs once per element — the declarative form of
`map(lambda raw_file: summary_create(raw_file=raw_file), files)`.

```yaml
  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 4
    inputs:
      raw_file: "{{ raw_file }}"
```

- `as` is required and names the element inside `inputs`.
- `map` must be exactly one reference to a list; it may point at
  `steps.<id>.output` or `steps.<id>.outputs.<name>`.
- An empty list starts zero runs; the output is an empty list, not a skip.
- The result list follows **input order**, not completion order.
- The list is complete only when all runs are done; the next step waits for the
  whole batch (a barrier join).
- One failed item fails the step and the step has no output. A loop that raises
  does not return a half-filled list. Items already running may finish; their
  results are discarded.
- Retry applies per item.
- Per-item tolerance is a data decision: declare `outputs: {ok, error}` on the
  task and evaluate it in the next step.
- `on_error: continue` is **not** allowed on a `map` step. A second tolerance
  layer would make the result ambiguous.
- Each `map` step gets its own `TaskInstance`, so two `map` steps on the same
  task never interleave.

### `concurrency`

| Value | Meaning |
|---|---|
| `1` (default) | strictly sequential; run `i+1` starts after `i` is done |
| `N > 1` | at most `N` runs active; admission follows input order |
| absent | same as `1` |

With `N > 1`, runs may overlap. Admission still follows input order; completion
order is free. There is no boolean `parallel`: `concurrency: 1` is the off
switch, `concurrency: N` adds the limit.

### Join

A step that consumes a list as a list runs once and waits for all elements:

```yaml
  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"   # list[str] → one run
```

Passing a `list[path]` to a `path` input is a type error. There is no implicit
fan-out magic.

v1 always waits for **all** elements. `any` / `n_of_m` joins are later.

### Ordering without data flow: `needs`

`needs` creates an edge without passing a value:

```yaml
  - id: sync
    task: accounting/sync_timeline
    needs: [create]
```

Use it when a step must run after another one but does not consume its output.
Pure data flow would not create the edge.

---

## 8. Conditions: `when` and skip propagation

```yaml
  - id: book
    task: accounting/book_entry
    needs: [review]
    when: "{{ steps.review.outputs.decision == 'approve' }}"
```

- `when` is evaluated in the step wrapper.
- The expression is tested with Python truthiness (non-empty strings,
  non-zero numbers, non-empty lists/dicts and `true` are true; empty
  strings/collections, `0`, `null` and `false` are false).
- Falsey → the step ends `skipped` without dispatching the body.
- Its outputs are `null`; dependent steps skip as well.
- A dependent whose reference ends `skipped` ends `skipped` without executing.
- A dependent whose reference **failed** ends `cancelled`.
- `skipped` is terminal: not retried, not a failure, not counted in
  `failed_steps`.
- On a `map` step, `when` is evaluated **once before fan-out** and must not
  reference the element (`as`).
- `when` is allowed on gates too; false skips the gate without showing a card.

---

## 9. Retry, `on_error` and timeouts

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

- `retry.attempts` is the **total** number of attempts including the first.
  Default `1` (no retry). `retry.delay` is seconds between attempts, default
  `0`.
- `attempts: 1` disables retry even when `defaults` specifies one.
- Retry is per body call; on `map`, per item.
- Retry on a subworkflow is allowed. Re-running it can repeat side effects;
  that is the author's call.
- `on_error: fail` (default) lets the workflow fail.
- `on_error: continue` records the step in `failed_steps` but lets the
  workflow continue. The step stays failed; dependent steps that need its
  outputs skip. Independent branches keep running.
- `on_error: continue` is forbidden on `map` steps. If `defaults` sets
  `continue`, a `map` step must override it with `on_error: fail` (or leave the
  default out of `defaults`).
- No automatic repair of invalid JSON: invalid output → `ok=False` / skip.
- No rollback: written artifacts remain; cleanup is a separate task or a later
  run.

`defaults` lives in the same fenced block as `steps`, not in the frontmatter,
and only supports `retry` and `on_error`. A step overrides it: a step-level
`retry` replaces the whole default retry block (a step that sets only
`attempts` does not inherit the default `delay`). Gates never inherit
`defaults`.

`timeout` on a step overrides the target task's timeout; on `map` it applies
per item. It is the only place a workflow can give a step more (or less) time
than its `task.md` default — including `0`, which removes the task's limit
for this step entirely.

---

## 10. Human gates

A gate is **always a human**. A check by an LLM is a normal `prompt`/`agent`
task whose output drives a `when`. A gate parks the run at `HALTED_APPROVAL`
until a person decides.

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

### Gate fields

| Field | Required | Meaning |
|---|---|---|
| `title` | one of title/instructions | card title (free text, **not** a 12-char header) |
| `instructions` | one of title/instructions | body text |
| `actions` | **yes** | ordered list of buttons; at least one |
| `actions[].id` | **yes** | unique; the value of `decision` |
| `actions[].label` | **yes** | button text |
| `actions[].description` | no | explanation below the button / in confirmation |
| `allow_free_text` | no | default `false`; `true` adds a free-text field |

### Gate behaviour

- The run parks at `HALTED_APPROVAL` until a human picks an action.
- Every action becomes a button, in the listed order. There is no fixed upper
  limit; the UI stacks the buttons.
- A gate implicitly outputs `decision` (`str` or `null`, the action id) and
  `comment` (`str`, may be empty), reachable as
  `steps.<id>.outputs.decision` / `steps.<id>.outputs.comment`. There is no
  `output`.
- `allow_free_text: true`: a free-text answer sets `decision: null` and puts
  the text into `comment`. Comparisons against an action id are then false, so
  handle `null` explicitly if needed.
- `title`, `instructions`, `label` and `description` may contain `{{ }}`.
- Gate `inputs` are resolved first in workflow scope
  (`{{ steps.process.outputs.partner }}`), then available inside the gate text
  as `{{ inputs.partner }}`. Gate texts may only reference the gate's own
  inputs.
- `assignee`, roles, deadlines and further actions come later.

Gates can express richer questions: several options, each with its own text
and concrete case values in the description.

---

## 11. Subworkflows

One `map` level covers most cases. For two levels, make the inner loop a
subworkflow.

`workflows/timeline/day_ingest/workflow.md`:

````markdown
---
type: workflow
title: Ingest one day
inputs:
  day:
    type: str
    description: Day to ingest
outputs:
  summaries:
    type: list[path]
    description: Created summaries
    from: "{{ steps.create.output }}"
---

```yaml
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
````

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
runs per file. A subworkflow exposes its named outputs as
`steps.<id>.outputs.<name>`; `steps.<id>.output` exists when the subworkflow
declares exactly one output.

The price is an extra file and a nested result
(`steps.days.outputs.summaries` is `list[list[path]]`). There is no `flatten`
yet.

### Relative step targets

A step target may also be given **relative to the containing workflow**:
a workflow at `timeline/ingest/process_file` can reference a sibling
definition folder in the same directory with just its name —
`task: create_summary` resolves to
`timeline/ingest/process_file/create_summary`. Resolution tries the raw
target as a full id first, then the target joined onto the containing
workflow's id, and validation canonicalises the step to the absolute id.
Nested definitions are pinned recursively at dispatch time, so a
subworkflow's own steps run from their pinned versions at any depth.

---

## 12. Execution and errors

Before dispatch the runner checks:

- every `id` is unique and matches the grammar,
- exactly one of `task`, `workflow`, `gate` is set,
- all references point at existing steps or inputs,
- the graph is acyclic,
- `map` has `as` and expects a list,
- `concurrency` is an integer ≥ 1 and only set with `map`,
- `timeout` is an integer ≥ 0 (`0` = no timeout),
- `when` is a valid expression and excludes the map element,
- every workflow output's `from` is valid and type-compatible,
- every `task`/`workflow` id resolves; passed inputs exist and match types,
- `on_error: continue` is not on a `map` step,
- a gate has at least one action, unique action ids, and a title or
  instructions; it has no `map`, `retry`, `on_error`, `timeout` or
  `concurrency`.

At run time:

- A step starts as soon as all references and `needs` are satisfied.
- Independent steps run in parallel.
- `map` admits runs in input order and at most `concurrency` at a time; results
  stay in input order. One failed item fails the step.
- `when` false → skipped; outputs `null`; dependents skip.
- `retry` repeats a failed body up to `attempts` before final failure.
- A failed step cancels its dependents (`cancelled`); independent branches
  continue.
- `on_error: continue` keeps the run going but records the step in
  `failed_steps`; its outputs are still `null`.
- The workflow ends failed if a non-tolerated step failed. Its result is still
  returned, with `null` for affected outputs.

### Error taxonomy

| Situation | Result |
|---|---|
| definition missing or invalid | error before dispatch |
| unknown step id or reference | error before dispatch |
| unknown step input or type mismatch | error before dispatch |
| cycle in the graph | error before dispatch |
| `map` without `as` | error before dispatch |
| `when` falsey | `skipped` |
| `on_error: continue` on `map` | error before dispatch |
| `timeout` not an integer ≥ 0 | error before dispatch |
| `retry`/`on_error`/`map`/`timeout` on a gate | error before dispatch |
| missing required input | error before dispatch |
| script exit ≠ 0 | body fails; wrapper/parse applies policy |
| step `timeout` | body fails |
| LLM/agent returns nothing | parse fails |
| output type mismatch | parse fails |
| `when` false | `skipped` |
| dependency skipped | dependent `skipped` |
| dependency failed | dependent `cancelled` |
| one `map` item failed | the step fails, no output |
| workflow output from a skipped/failed step | `null` |

Definition errors raise. Runtime errors live in the call result so the workflow
can apply `retry` / `on_error`.

---

## 13. What v1 cannot do

- nested `map` loops (use subworkflows),
- join modes other than "wait for all" (`any`, `n_of_m`),
- a workflow-wide concurrency budget; `concurrency` is per step,
- trigger/schedule definitions (the framework owns cron),
- a dedicated gate card (gates reuse the question card),
- `assignee`, roles, deadlines,
- definition-version pinning in the UI (runs are frozen per run anyway).

---

## 14. Cookbook

### Loop over files

```text
files = get_unlinked_raw_files()
for f in files:
    summary_create(f)
    summary_doublecheck(f)
```

becomes:

```yaml
steps:
  - id: find
    task: timeline/find_unlinked_raw_files

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: f
    inputs:
      raw_file: "{{ f }}"

  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"
    as: summary
    inputs:
      timeline_item: "{{ summary }}"
```

### Conditional branch

```yaml
steps:
  - id: classify
    task: mail/classify
    inputs:
      message: "{{ inputs.message }}"

  - id: archive
    task: mail/archive
    when: "{{ steps.classify.outputs.category != 'invoice' }}"
    inputs:
      message: "{{ inputs.message }}"

  - id: book
    task: mail/book
    needs: [classify]
    when: "{{ steps.classify.outputs.category == 'invoice' }}"
    inputs:
      message: "{{ inputs.message }}"
```

### Approve before a side effect

```yaml
steps:
  - id: draft
    task: accounting/draft_entry
    inputs:
      entry: "{{ inputs.entry }}"

  - id: review
    gate:
      title: "Review {{ inputs.partner }}"
      instructions: |
        Amount: {{ inputs.amount }}
      actions:
        - id: approve
          label: Approve
        - id: reject
          label: Reject
    inputs:
      partner: "{{ steps.draft.outputs.partner }}"
      amount: "{{ steps.draft.outputs.amount }}"

  - id: book
    task: accounting/book_entry
    needs: [review]
    when: "{{ steps.review.outputs.decision == 'approve' }}"
    inputs:
      entry: "{{ steps.draft.output }}"
```

### Tolerate a non-critical step

```yaml
steps:
  - id: notify
    task: mail/notify
    on_error: continue
    inputs:
      message: "{{ inputs.message }}"

  - id: archive
    task: mail/archive
    inputs:
      message: "{{ inputs.message }}"
```

`archive` does not depend on `notify`, so it runs regardless; `notify` appears
in `failed_steps` but does not fail the run.
