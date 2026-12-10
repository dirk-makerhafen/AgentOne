---
type: concept
status: draft
updated: 2026-12-10
tags: [workflow, format, task-md, draft]
---

# Task Format — `task.md`

> **Current authoring guide:** [docs/workflows/task-format.md](../workflows/task-format.md).
> This file is the design note.

## 1. Goal

A **task** is a small, named unit with:

- declared **inputs**,
- one or more **outputs**,
- exactly one **implementation**: `prompt`, `agent` or `script`.

`invoke_task` reads `task.md`, validates the inputs and runs the matching
implementation. Chaining, loops and conditions are **not** part of a task —
that is a workflow.

## 2. Layout and ids

```text
workflows/
  timeline/
    find_unlinked_raw_files/
      task.md
      get_unlinked_raw_files.py
    summary_create/
      task.md
    summary_lint/
      task.md
      lint_timeline_item.py
```

- Tasks live under `workflows/<domain>/<task>/task.md`, relative to the
  scope's manifest directory (for a workspace: `<workspace>/.agentone/`).
- The task id is the path without the filename: `timeline/summary_create`.
- Implementation files live next to `task.md`.

`invoke_task("timeline/summary_create")` therefore resolves to
`workflows/timeline/summary_create/task.md`.

### Definition ids

The same grammar applies to `task.md` and `workflow.md`:

- one or more segments separated by `/`, e.g. `timeline/summary_create` or
  `timeline/daily/ingest`,
- each segment matches `[a-z][a-z0-9_]*`,
- the folder path mirrors the id segment by segment.

`TaskDefinition.name` stores the full id, `group_name` stores everything
before the last segment. The full id is the lookup key because
`unique_together` covers `name` but not `group_name`, so two domains may not
both own a `check`.

## 3. The three task types

| Type | Implementation | Body | Typical use |
|---|---|---|---|
| `prompt` | exactly one LLM call, no tools | prompt | classify, summarise, short answers |
| `agent` | agent session with tools | instructions | read/write files, research |
| `script` | subprocess | shell or Python script | deterministic work |

The split is deliberately coarse. `prompt` is cheap and predictable;
`agent` may act; `script` is reproducible.

In all three cases the **body is the implementation**:

- `prompt`/`agent`: prose in which `{{input}}` is substituted.
- `script`: a shell or Python script that reads inputs from environment
  variables.

## 4. Common schema

```yaml
---
type: agent
title: Create timeline entry                 # optional, for the UI
description: Turns a raw file into a timeline entry.

inputs:
  raw_file:
    type: path
    description: Path to the raw file
    required: true

output:
  type: path
  description: Path of the created timeline entry

# or several named outputs:
# outputs:
#   summary:
#     type: path
#   issues:
#     type: list[str]

# optional:
timeout: 300            # seconds
cwd: workspace          # workspace (default) | task
shell: bash             # script only; bash (default) | zsh | sh | python3
model: default          # prompt/agent only; v1 accepts only "default"
tools: []               # agent only; [] = no tools, omitted = inherited
---
Body: prompt, instructions or script.
```

### Field reference

| Field | Required | Meaning |
|---|---|---|
| `type` | yes | `prompt`, `agent` or `script` |
| `inputs` | no | map of inputs; empty/absent = none |
| `output` | no | one unnamed output; absent = `none` |
| `outputs` | no | several named outputs; alternative to `output` |
| `title` | no | short name for the GUI |
| `description` | no | one sentence for the GUI |
| `timeout` | no | seconds; default 300, 1800 for `agent` |
| `cwd` | no | `script` only; `workspace` (default) or `task` |
| `model` | no | `prompt`/`agent` only; v1 accepts only `default` (= session model) |
| `tools` | no | `agent` only; allowlist; absent = inherited tools, `[]` = no tools |
| `max_steps` | no | `agent` only; upper bound for agent steps |
| `shell` | no | `script` only; `bash` (default), `zsh`, `sh`, `python3` |

At most one of `output` and `outputs` is allowed; both together are an error.
If neither is set, the result is empty (`none`).

Unknown frontmatter keys (Obsidian fields such as `updated`, `tags` or
`status`) are ignored and are not an error.

There is **no** `call` field. For `script` the command lives in the body.

A task has no `steps`, no `when`, no `retry` and no `needs`. Retry and
`on_error` are workflow concerns (`09-workflow-format.md` §6).

## 5. Inputs

`inputs` is **always a map**, even with a single input. That avoids special
cases and keeps the GUI simple.

```yaml
inputs:
  raw_file:
    type: path
    description: Path to the raw file
    required: true
  limit:
    type: int
    description: Maximum number
    required: false
    default: 50
```

### Required and default

- `required` absent → the input is required.
- `required: true` → required.
- `default` set → optional; if the input is missing, `default` applies.
- `required: false` without `default` → optional, value is `null`.

There is no dedicated `null` type. `null` only means "not set" and only occurs
on optional inputs.

### Types (v1)

| Type | Meaning | Example |
|---|---|---|
| `str` | text | `"Hallo"` |
| `path` | file/folder path | `raw/…/message.md` |
| `int` | integer | `50` |
| `bool` | boolean | `true` |
| `list[path]` | list of paths | `["a.md", "b.md"]` |
| `list[str]` | list of strings | `["a", "b"]` |
| `json` | arbitrary JSON | `{...}` |

### Reserved names

These values are always available and are **not** declared. The table covers
`task.md` and `workflow.md`; which names are available depends on the
definition type.

| Name | Applies to | Meaning |
|---|---|---|
| `workspace_root` | both | absolute path to the workspace root |
| `task_dir` | `task.md` | absolute path to the task folder |
| `task_id` | `task.md` | e.g. `timeline/summary_create` |
| `workflow_dir` | `workflow.md` | absolute path to the workflow folder |
| `workflow_id` | `workflow.md` | e.g. `timeline/ingest_raw_files` |

Inside a `script` body they are called `WORKSPACE_ROOT`, `TASK_DIR` and
`TASK_ID` (see §7). `workflow.md` has no script body; there only the
`{{ }}` names exist.

`workspace_root` can be overridden at the call site (tests, other
workspaces). Declaring a reserved name as an input anyway is an error.

### Paths

`path` values are passed **as given**; the runner does not turn them into
absolute paths. The body resolves relative paths against its working
directory:

- `cwd: workspace` (default) → relative to the workspace root.
- `cwd: task` → relative to the task folder.

For files next to `task.md` use `{{task_dir}}` or `$TASK_DIR`.
`path` inputs are not checked for existence (§11).

## 6. Outputs

A task has either **one unnamed** output (`output`) or **several named** ones
(`outputs`). Both at once is an error.

### One output

```yaml
output:
  type: list[path]
  description: Raw files without a timeline entry
```

stdout or the LLM answer is parsed directly into `type`.

### Several outputs

```yaml
outputs:
  summary:
    type: path
    description: Created timeline file
  issues:
    type: list[str]
    description: Problems found; empty = ok
```

Every output has `type` and `description`. stdout or the LLM answer must then
be a **JSON object with exactly these keys**; every value is parsed by its
type.

Script:

```bash
python3 "$TASK_DIR/create_summary.py" "$TASK_INPUT_RAW_FILE"
# stdout: {"summary": "timeline/.../x.md", "issues": ["link missing"]}
```

Prompt/agent (at the end of the body):

```text
Answer with JSON only, without code fences:
{"category": "...", "confidence": 0}
```

All declared outputs are mandatory. Optional outputs may come later.

This strictness applies to **tasks**. A workflow result may be incomplete:
outputs that reference skipped or failed steps are `null` (see
`09-workflow-format.md` §7 and §8).

### Types

`none`, `str`, `path`, `int`, `bool`, `list[path]`, `list[str]`, `json`.
`none` only makes sense for `output`; named outputs need a real type.

### Parsing

| Type | one output (`output`) | named output (`outputs`) |
|---|---|---|
| `none` | content irrelevant; only success counts | not allowed |
| `str` | stdout / LLM answer, trimmed | JSON string |
| `path` | trimmed, validated as a path | JSON string |
| `int` / `bool` | parsed | JSON number / JSON boolean |
| `list[path]` / `list[str]` | JSON array; otherwise one line per item | JSON array |
| `json` | JSON | JSON |

With `outputs`, JSON always wins. Line lists only exist for a single output.

One surrounding code fence (`` ```json … ``` ``) and surrounding blank lines
are removed. That is normalisation, not repair: missing keys, broken JSON or
extra text still lead to `ok=False`.

For `prompt` and `agent` the body should end with a clear return instruction,
for example:

```text
At the end, print only the path of the created file.
```

`invoke_task` does **not** append a return instruction. The body stays fully
visible and is solely responsible for what it prints.

### Result

```python
result.outputs          # always a dict, e.g. {"summary": Path(...), "issues": [...]}
result.output           # only with exactly one output; otherwise an error
```

With `output` the key in `outputs` is `result`. Without an output, `outputs`
is empty and `output` is `None`.

## 7. Script tasks

The body is a complete script. By default it runs with bash; with
`shell: python3` the body is Python. Short things go inline; anything longer
is called from a file next to `task.md`.

```yaml
---
type: script
title: Lint a timeline entry
inputs:
  timeline_item:
    type: path
    description: Path to the timeline entry
output:
  type: str
  description: Lint results
shell: bash
---
python3 "$TASK_DIR/lint_timeline_item.py" "$TASK_INPUT_TIMELINE_ITEM"
```

A second example with a single command:

```yaml
---
type: script
output:
  type: list[path]
  description: Raw files without a timeline entry
---
python3 "$TASK_DIR/get_unlinked_raw_files.py" "$WORKSPACE_ROOT"
```

Short Python inline:

```yaml
---
type: script
shell: python3
inputs:
  text:
    type: str
    description: Text
output:
  type: str
  description: Uppercased text
---
import os

print(os.environ["TASK_INPUT_TEXT"].upper())
```

### Rules

- The body runs as a script, not line by line.
- `shell` selects the interpreter: `bash` (default), `zsh`, `sh` or
  `python3`.
- For `bash`, `zsh` and `sh` the runner sets `-euo pipefail` (`sh` only
  `-eu`). `python3` gets no such flags; the script signals failure with a
  non-zero exit code.
- Working directory: `workspace` (default, equals `workspace_root`) or
  `task` (`cwd: task`).
- stdout is the result, stderr is log.
- Exit code ≠ 0 → task failed.
- With shell interpreters pipes, redirects, loops and `&&` are allowed. With
  `python3` normal Python applies.
- Longer logic belongs in a file next to `task.md` (Python, shell, whatever
  fits) and is called from the body.

### How the body runs

The body is written to a temporary file and started with the chosen
interpreter — not as a `-c` snippet. Therefore:

- `bash`/`zsh`/`sh`: `$0` is the temp file, `TASK_DIR` stays the real task
  folder.
- `python3`: `__file__` points at the temp file. To import from the task
  folder use `sys.path.insert(0, os.environ["TASK_DIR"])`.
- stdin is empty and closed. Inputs arrive exclusively via `TASK_INPUT_*`.

### Inputs in the script body

Inputs arrive **not** as `{{placeholder}}` but as environment variables:

| Variable | Content |
|---|---|
| `TASK_INPUT_<NAME>` | value of the input, name uppercased |
| `WORKSPACE_ROOT` | absolute path to the workspace root |
| `TASK_DIR` | absolute path to the task folder |
| `TASK_ID` | e.g. `timeline/summary_create` |

Value rendering:

| Type | Rendering |
|---|---|
| `str`, `path`, `int` | unchanged as text |
| `bool` | `true` / `false` |
| `list[path]`, `list[str]` | one item per line |
| `json` | JSON text |

With `shell: python3` you read them via `os.environ`:

```python
import os

text = os.environ["TASK_INPUT_TEXT"]
files = os.environ["TASK_INPUT_FILES"].splitlines()
```

Example with a list:

```bash
while IFS= read -r file; do
  [ -n "$file" ] && python3 "$TASK_DIR/ingest.py" "$file"
done <<< "$TASK_INPUT_FILES"
```

**Why no `{{placeholder}}` in the script body?** In prose, substitution is
natural; in a script there are already variables and quoting. Two mechanisms
for the same thing would be error-prone. This way the body stays a normal
script that can also be tested on its own.

### Inline or file?

| Situation | Place |
|---|---|
| One command, a few flags | inline in the body |
| `mkdir`, `cp`, `rm`, a small loop | inline in the body |
| Parse arguments, process JSON, tests | file next to it |
| Reuse by other tasks | file next to it |

## 8. Prompt and agent tasks

### `prompt`

```yaml
---
type: prompt
inputs:
  text:
    type: str
    description: Text to classify
output:
  type: str
  description: One of five categories
---
Classify the following text into exactly one category:
invoice, request, newsletter, internal_note, other.

{{text}}

Print only the category.
```

- Exactly one LLM call.
- No tools, no filesystem, no session.
- The body is rendered with the inputs.
- A literal `{{` is written `\{{`. The renderer removes the backslash and
  leaves the rest unchanged — so prompt examples and Jinja/Mustache snippets
  stay intact in the body.

### `agent`

```yaml
---
type: agent
inputs:
  raw_file:
    type: path
    description: Path to the raw file
output:
  type: path
  description: Path of the new timeline entry
---
Read {{raw_file}} and create a timeline entry from it under
timeline/<year>/<month>/<day>/.

Follow the existing timeline conventions.
Never change files under raw/.
At the end, print only the path of the new file.
```

- Agent session with tools.
- Working directory is the workspace root.
- The body is the instruction.
- Optional: `model`, `tools`, `max_steps`.
- Every agent step gets a **fresh child session**. There is no fork of the
  caller's chat and no shared context between steps; the instruction must
  carry everything the agent needs.
- `model` is the session model in v1: the field is accepted only as
  `default`. Explicit model ids and quality tiers are later.
- `tools` absent means the inherited tool set; `tools: []` means **no**
  tools.
- `tools` is the only restriction for now. Explicit write boundaries may come
  later; until then the prompt and `regeln.md` rules apply.

## 9. `invoke_task`

`invoke_task` is the single entry point for `task.md` and `workflow.md`.
There is **no blocking variant**: the return value is an `AgentTaskCall`,
exactly like a framework task. If you need the value, return the call from a
task (auto-await) or call `call.get_result()`.

```python
call = invoke_task(
    "timeline/summary_create",
    session=session,
    raw_file="raw/emails/.../message.md",
)
```

### Signature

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

- `task`: id (`timeline/summary_create`) or path to the definition folder.
  The name is historical; `invoke_task` also resolves workflow ids against
  `workflow.md`.
- `session`: the session the run belongs to. There is no default; cron, CLI
  and tools pass their own session.
- `workspace_root`: defaults to the session's workspace root.
- `**inputs`: must match the declared inputs.

### Bound tool variant

For agents there is a thin wrapper carrying `_session`:

```python
def workflow_run(_session: Session, task: str, **inputs) -> AgentTaskCall:
    return invoke_task(task, session=_session, **inputs)
```

The wrapper only passes the session through. It is allowlisted per agent in
the manifest; `invoke_task` itself is not a task-allowlist question.

### Pipeline

```text
1. Resolve the definition (task.md or workflow.md)
2. Register the folder in the install repo, derive the tree SHA,
   get_or_create TaskDefinition / TaskDefinitionVersion
3. Validate the schema (type, inputs, output/outputs, body)
4. Validate the inputs: required, types, defaults, unknown names
5. Create and dispatch the AgentTaskCall on the pinned version
```

The install repo is the existing content-addressed store
(`registry/install_repo.py`): the definition folder is synced into the
scope's install repo and its git tree SHA becomes
`TaskDefinitionVersion.commit`. At run time the folder is extracted from
there into `<scope>/var/cache/runtime/<tdv_pk>/`
(`runtime/runtime_folder.py`), on demand, with the usual `.last_used`
cleanup. No new cache directory and no new garbage collector.

### Re-invocation

The root call is looked up by `TaskInstance` (the framework dedupes on
definition version, session, session version and arguments) plus the call
arguments. If such a call exists and is still active or ended successfully,
it is returned unchanged — a retried or double-clicked invocation resumes
the existing run instead of starting a second one. A failed root call
produces a new call; explicit replay/force options belong to the UI.

Step calls are compiled deterministically from step ids and resolved inputs,
so the reuse extends to the whole tree: an interrupted run continues with
the calls that already exist.

### Result

The call ends with a `TaskResult`:

```python
@dataclass
class TaskResult:
    task: str
    type: str
    ok: bool
    outputs: dict[str, object]
    stdout: str
    stderr: str
    error: str | None
    failed_steps: list[str]      # workflows only
    step_counts: dict[str, int]  # workflows only
    duration_s: float

    @property
    def output(self) -> object | None:
        ...
```

`outputs` is always a dict. With `output` the only key is `result`; without
an output it is empty. `output` is a convenience for exactly one output and
raises with several. For `prompt`/`agent`, `stdout` holds the raw answer
text (`stderr` is usually empty); for `script` the real process streams.

`failed_steps` lists the ids of steps that ended in failure, including
tolerated ones (`on_error: continue`). `step_counts` counts steps per
outcome: `succeeded`, `failed`, `skipped`, `cancelled`.

`ok` is `False` when the run failed; a workflow whose only failures were
tolerated keeps `ok = True` and still lists them in `failed_steps`. A
workflow chains `result.outputs["name"]` into the next task.

## 10. Errors

| Situation | Behaviour |
|---|---|
| `task.md` missing | error before dispatch |
| unknown task type | error before dispatch |
| required input missing | error before dispatch |
| unknown placeholder | error before dispatch |
| `output` and `outputs` together | error before dispatch |
| output key missing or extra | `ok=False` |
| reserved name as input | error before dispatch |
| script exit ≠ 0 | `ok=False`, stderr in the error |
| timeout | `ok=False` |
| output not parsable | `ok=False` |
| LLM/agent returns nothing | `ok=False` |

Definition errors (missing file, wrong schema) may raise. Runtime errors land
in the `TaskResult` so a workflow can decide.

Invalid JSON is **not** repaired automatically. The step ends with
`ok=False`. A workflow can retry it; there is no content repair (asking the
LLM again for JSON).

## 11. Validation

`invoke_task` checks before dispatch:

- `type` is known,
- `inputs` is a map, every entry has `type` and `description`,
- at most one of `output` and `outputs` is set; both together are an error,
- every output has a known type,
- `outputs` is a non-empty map, every entry has `type` and `description`,
- `script` has a non-empty body,
- `prompt`/`agent` have a non-empty body,
- `shell`/`cwd` only for `script`, `model`/`tools`/`max_steps` only for
  `prompt`/`agent`,
- `max_steps` is an integer ≥ 1,
- `timeout` is an integer ≥ 1,
- all `{{placeholders}}` are declared or reserved (prompt/agent only);
  brackets escaped with `\{{` do not count as placeholders,
- required inputs are present,
- no unknown inputs,
- no reserved name is declared,
- the id matches the grammar in §2.

`path` inputs are **not** checked for existence. Whether a file exists is up
to the task.

Optional later:

- `path` outputs exist after the run,
- `enum` values,
- `pattern` for strings.

## 12. Examples from existing flows

The names come from an external wiki store. The table is illustrative, not
normative; it shows how existing flows fall into the format.

| Flow | Canonical type | Note |
|---|---|---|
| `find_unlinked_raw_files` | `script` | body calls Python |
| `summary_create` | `agent` | body is the prompt; output `path` |
| `summary_doublecheck` | `agent` | input `timeline_item`; output `str` or `none` |
| `summary_lint` | `script` | body calls `$TASK_DIR/lint_timeline_item.py` |
| `daily_summary_create` | `agent` | input `date`; output `path` |
| `daily_summary_doublecheck` | `agent` | input `summary`/`date`; output `str` |
| `monthly_summary_create` | `agent` | input `month`; output `path` |
| `monthly_summary_doublecheck` | `agent` | input `summary`/`month`; output `str` |
| `index_files_update` | `script` | probably `create_index_files.py` |
| `index_file_doublecheck` | `agent` | checks an index; output report |
| `ingest_raw_files` | **workflow** | contains a loop, so a workflow |
| `ingest_raw_file` | open | `task.py` looks like a misnamed `task.md` |

The split is a proposal. In particular `index_files_update` and
`index_file_doublecheck` may also become several tasks.

## 13. Decisions

| Question | Decision |
|---|---|
| `inputs` vs. `input` | only `inputs` |
| appending a return contract | no; the body contains the return instruction |
| JSON retry | no; invalid JSON → `ok=False` |
| agent guardrails | `tools` is enough for now; write boundaries later |
| path resolution | as given; relative to the body's working directory |
| check `path` existence | no, not by default |
| interpreter | `bash`, `zsh`, `sh`, `python3` |
| API shape | `invoke_task` returns an `AgentTaskCall`; no blocking variant |
| session | explicit parameter; the tool wrapper passes `_session` through |
| versioning | install-repo tree SHA plus runtime snapshot per run (v1) |
| snapshot storage | install repo + `var/cache/runtime/<tdv_pk>/`, no new cache |
| reserved names | see §5; applies to `task.md` and `workflow.md` |
| definition ids | `/`-separated `[a-z][a-z0-9_]*` segments, nested allowed |
| `tools` semantics | absent = inherited; `[]` = no tools |
| `model` | session model in v1; only `default` accepted |
| agent session | fresh child session per step, never a fork |
| skipped steps | own terminal state `ENDED_SKIPPED` |
| failed `map` item | one failed item fails the step; tolerance belongs in the task |
| gates | mapped onto `ask_user` (`HALTED_APPROVAL`) |
| re-invocation | reuses the existing calls for the same instance and args |
