# Creating workflows — agent guide

Read this when a user asks you to create or change a task or workflow. It covers
only the files and folders you need. The full reference is
[README.md](README.md), [task-format.md](task-format.md) and
[workflow-format.md](workflow-format.md).

---

## 1. Where files go

Create a folder under the **user** scope:

```bash
mkdir -p ~/.agentone/workflows/<domain>/<name>
```

```text
~/.agentone/workflows/
  <domain>/
    <name>/
      task.md          # OR workflow.md — never both
      helper.py        # optional files used by the task
```

- The definition id is the path below `workflows/`, e.g.
  `timeline/summary_create`.
- Each segment must match `[a-z][a-z0-9_]*`. Nested domains such as
  `timeline/daily/ingest` are fine.
- Supporting scripts/templates sit next to `task.md`.
- A folder contains exactly one of `task.md` / `workflow.md`.

Other scopes exist (project, workspace, global), but the user scope is the one
the user can edit and run in the UI. Use it unless told otherwise.

---

## 2. Task or workflow?

| Use | File |
|---|---|
| One unit of work: call an LLM, run a script, or do an agent job | `task.md` |
| Several connected units, a loop (`map`), a condition (`when`), or a human gate | `workflow.md` |

A task does one thing. A workflow composes tasks.

---

## 3. `task.md`

### Script task

```markdown
---
type: script
title: Find unlinked raw files
description: Lists raw files without a timeline entry.
inputs:
  limit:
    type: int
    description: Maximum number of files
    default: 50
output:
  type: list[path]
  description: Raw files without an entry
---
python3 "$TASK_DIR/find_files.py" "$WORKSPACE_ROOT" "$TASK_INPUT_LIMIT"
```

The body is a complete bash script. Inputs arrive as `TASK_INPUT_<NAME>`
(uppercase); `TASK_DIR`, `WORKSPACE_ROOT` and `TASK_ID` are also set.

### Prompt task (one LLM call, no tools)

```markdown
---
type: prompt
inputs:
  text:
    type: str
    description: Text to classify
output:
  type: str
  description: One category
---
Classify the following text as invoice, request or other.

{{text}}

Print only the category.
```

### Agent task (a fresh agent session with tools)

```markdown
---
type: agent
inputs:
  raw_file:
    type: path
    description: File to process
output:
  type: path
  description: Created file
---
Read {{raw_file}} and create a timeline entry for it.
Follow the workspace conventions and never modify raw files.
Finish by calling final_result with the path of the new file.
```

Agent instructions must be **self-contained**: the agent does not see the
user's chat or other steps.

Both `prompt` and `agent` bodies are **Jinja2 templates**: `{{ input }}` renders
a declared input or reserved name, and `{% if %}` / `{% for %}` add control
flow. Unknown variables are an error before dispatch. A body conditional only
shapes the text; to skip a step entirely use `when` in the workflow.

### Task frontmatter fields

| Field | Required | Meaning |
|---|---|---|
| `type` | yes | `script`, `prompt` or `agent` |
| `title`, `description` | no | shown in the UI |
| `inputs` | no | map; every entry has `type` and usually `description` |
| `output` | no | one unnamed output: `{type, description}` |
| `outputs` | no | several named outputs: `{name: {type, description}}` |
| `parser` | no | result mapping: `auto` (default) / `json` / `lines` / `csv` / `kv`. `lines`+`csv` map positional text onto named outputs, `kv` maps `key: value` lines by key name (no JSON needed); an output may add `values: [...]` as a string enum |
| `corrections` | no | agent only; default `0`. Attempts to have the same child session correct an unparsable reply before failing (error on prompt/script) |
| `timeout` | no | seconds; default `0` = no timeout |
| `shell`, `cwd` | script only | `bash`/`zsh`/`sh`/`python3`; `workspace`/`task` |
| `model` | prompt/agent | only `default` (run session's model) |
| `tools` | agent | omit = inherit tools; `[]` = no tools |
| `agent` | agent | subagent name to spawn |

Use **either** `output` **or** `outputs`, never both. Named outputs must be a
JSON object with exactly those keys.

Types: `str`, `path`, `int`, `bool`, `list[str]`, `list[path]`, `json`.

---

## 4. `workflow.md`

Frontmatter declares metadata, inputs and outputs. The body has prose plus
**exactly one** fenced YAML block containing `steps`.

````markdown
---
type: workflow
title: Ingest raw files
description: Create and check a summary for every unlinked raw file.
inputs:
  limit:
    type: int
    description: Maximum number of files
    default: 50
outputs:
  summaries:
    type: list[path]
    description: Created timeline files
    from: "{{ steps.create.output }}"
---

Finds raw files, creates one summary per file, then asks a human to review.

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
    concurrency: 2
    inputs:
      raw_file: "{{ raw_file }}"

  - id: review
    gate:
      title: Review created entries
      instructions: "Check the created entries: {{ inputs.summaries }}"
      actions:
        - id: approve
          label: Approve
        - id: reject
          label: Reject
    inputs:
      summaries: "{{ steps.create.output }}"

  - id: publish
    task: timeline/publish
    needs: [review]
    when: "{{ steps.review.outputs.decision == 'approve' }}"
```
````

### Step fields

| Field | Meaning |
|---|---|
| `id` | unique step id, `[a-z][a-z0-9_]*` |
| `task` / `workflow` / `gate` | exactly one kind |
| `inputs` | values and `{{ }}` references |
| `map` + `as` | run once per list element |
| `concurrency` | max parallel map items, default 1 |
| `needs` | ordering edge without passing data |
| `when` | truthy `{{ }}` expression (Python semantics); falsey skips the step |
| `retry` | `{attempts, delay}`; attempts includes the first try |
| `on_error` | `fail` (default) or `continue` |
| `timeout` | seconds, overrides the task timeout (`0` = no timeout) |

Workflows can put `defaults: {retry, on_error}` in the same YAML block.

### References

| Reference | Meaning |
|---|---|
| `{{ inputs.name }}` | workflow input |
| `{{ steps.id.output }}` | single unnamed output of a step |
| `{{ steps.id.outputs.name }}` | named output of a step |
| `{{ element }}` | current `map` element, inside that step's `inputs` |
| `{{ workspace_root }}` / `{{ workflow_dir }}` / `{{ workflow_id }}` | reserved |

A value that is exactly one reference keeps its type. Text around a reference is
interpolated. Write `\{{` for a literal `{{`.

**Use `steps.id.outputs.name` for named outputs**, even when there is only one.
`steps.id.output` is for a task with `output:` or a workflow with one output.

### Rules that prevent most errors

- `map` needs `as`; its value must be a list. One failed item fails the step.
- Do **not** use `on_error: continue` on a `map` step.
- `when` on a `map` step is evaluated once and cannot use the element name.
- A gate needs at least one action and a `title` or `instructions`.
- A gate outputs `decision` (action id or `null`) and `comment`.
- Gate text may only use the gate's own `inputs`; pass step outputs in through
  the gate's `inputs` first.
- Every reference must point at an existing input, step, map element or
  reserved name.
- `retry.attempts` is total attempts: `1` means no retry.

---

## 5. Check and start

Validate offline before telling the user it is done:

```bash
venv/bin/python manage.py workflow validate <domain>/<name>
```

Start it from the **Flows** UI (`/app/flows`), or with the `workflow_run` tool:

```text
workflow_run(task="timeline/ingest_raw_files", limit=10)
```

The unified `workflow` tool covers the rest: `workflow(action="list")`,
`workflow(action="list", source="timeline")`,
`workflow(action="start", source="timeline/ingest_raw_files", inputs={"limit": 10})`,
`workflow(action="show", source=..., run_id=...)`,
`workflow(action="result", ...)`, `workflow(action="stop", ...)`,
`workflow(action="validate", ...)`, `workflow(action="set_workflow_root",
directory=...)` and `workflow(action="get_workflow_root")`.
