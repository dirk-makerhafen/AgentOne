# Task format — `task.md`

**Scope:** the complete authoring contract for a `task.md` definition.
For composition see [workflow-format.md](workflow-format.md); for a one-page
field list see [frontmatter-reference.md](frontmatter-reference.md).

---

## 1. What a task is

A task is a small, named unit with:

- declared **inputs**,
- zero or more **outputs**,
- exactly one **implementation**: `prompt`, `agent` or `script`.

A task does **not** chain, loop or branch. That is a workflow's job. A task has
no `steps`, no `when`, no `needs`, no `retry` and no `on_error`.

---

## 2. Layout and id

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

- The task lives at `workflows/<domain>/<name>/task.md`, relative to the
  scope's manifest folder (for a workspace: `<workspace>/.agentone/`).
- The id is the path without the filename: `timeline/summary_create`.
- Implementation files live next to `task.md` and are reached through
  `TASK_DIR` / `{{ task_dir }}`.
- The folder is the versioning unit. Editing **any** file in it mints a new
  definition version; a running workflow keeps its old snapshot.

---

## 3. The three implementation types

| Type | Implementation | Body | Typical use |
|---|---|---|---|
| `prompt` | exactly one LLM call, no tools, no session | Jinja2 prompt | classify, summarise, extract, short answers |
| `agent` | a fresh child agent session with tools | Jinja2 instruction | read/write files, research, multi-step work |
| `script` | a subprocess | shell or Python script | deterministic work, file operations |

The split is deliberately coarse: `prompt` is cheap and predictable, `agent`
may act, `script` is reproducible.

In all three cases the **body is the implementation**:

- `prompt` / `agent`: a Jinja2 template; `{{ input }}` variables plus
  `{% if %}` / `{% for %}` control flow.
- `script`: a complete script that reads inputs from environment variables
  (`TASK_INPUT_*`), not from placeholders.

---

## 4. Common frontmatter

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

# optional:
timeout: 300            # seconds; default 0 = no timeout
# cwd: workspace        # script only: workspace (default) | task
# shell: bash           # script only: bash (default) | zsh | sh | python3
# model: default        # prompt/agent only; v1 accepts only "default"
# tools: []             # agent only; [] = no tools, omitted = inherited
# max_steps: 40         # agent only; agent step limit
# agent: coding         # agent only; override the subagent name
---
Body: prompt, instruction or script.
```

### Field reference

| Field | Required | Applies to | Meaning |
|---|---|---|---|
| `type` | **yes** | all | `prompt`, `agent` or `script` |
| `inputs` | no | all | map of inputs; absent = none |
| `output` | no | all | one unnamed output; absent = `none` |
| `outputs` | no | all | several named outputs; alternative to `output` |
| `parser` | no | all | how raw result text maps onto the outputs: `auto` (default), `json`, `lines`, `csv`, `kv` — see §6 |
| `corrections` | no | `agent` only | correction attempts after an unparsable result, sent to the same child session; default `0` — see §6 |
| `title` | no | all | short name in the UI |
| `description` | no | all | one sentence for the UI |
| `timeout` | no | all | seconds; default `0` = no timeout (an explicit value, e.g. `300`, re-enables it) |
| `cwd` | no | `script` | `workspace` (default) or `task` |
| `shell` | no | `script` | `bash` (default), `zsh`, `sh`, `python3` |
| `model` | no | `prompt`/`agent` | v1 accepts only `default` (= the run session's model and routing policy) |
| `tools` | no | `agent` | allowlist; absent = inherited, `[]` = no tools |
| `max_steps` | no | `agent` | upper bound for agent steps |
| `agent` | no | `agent` | name of the subagent to spawn; default = caller's agent |

At most one of `output` and `outputs` is allowed; both together are an error.
If neither is set, the result is empty (`outputs == {}`).

Unknown frontmatter keys (Obsidian fields such as `updated`, `tags`, `status`)
are ignored and are not an error.

There is **no** `call` field. For `script` the command lives in the body.

---

## 5. Inputs

`inputs` is always a map, even with a single input:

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
- `default` set → optional; the default applies when the input is missing.
- `required: false` without `default` → optional, value `null`.
- `required: true` plus a `default` is an error.

There is no `null` type. `null` only means "not set" and only occurs on optional
inputs.

### Types

| Type | Meaning | Example |
|---|---|---|
| `str` | text | `"Hallo"` |
| `path` | file or folder path | `raw/…/message.md` |
| `int` | integer | `50` |
| `bool` | boolean | `true` |
| `list[path]` | list of paths | `["a.md", "b.md"]` |
| `list[str]` | list of strings | `["a", "b"]` |
| `json` | arbitrary JSON | `{...}` |

Inputs are coerced at the call site, so a `path` accepts a string and an `int`
accepts an integral string (CLI/cron callers pass text).

### Reserved names

These values are always available in the body and are **not** declared:

| Name | Meaning |
|---|---|
| `workspace_root` | absolute path to the workspace root |
| `task_dir` | absolute path to the task folder |
| `task_id` | the definition id, e.g. `timeline/summary_create` |

Declaring a reserved name as an input is an error. In a `script` body they are
environment variables (`WORKSPACE_ROOT`, `TASK_DIR`, `TASK_ID`) instead of
`{{ }}` names.

`prompt` / `agent` bodies are Jinja2 templates: inputs and reserved names are
plain template variables (`{{ task_dir }}`). Input names `true`, `false`,
`none`, `loop`, `inputs` and `steps` are rejected because they collide with
Jinja syntax or the workflow reference namespaces.

### Paths

`path` values are passed **as given**. The runner does not make them absolute.
The body resolves relative paths against its working directory:

- `cwd: workspace` (default) → the workspace root,
- `cwd: task` → the task folder.

For files next to `task.md`, use `{{task_dir}}` / `$TASK_DIR`. A `path` input is
**not** checked for existence; existence is the task's business.

---

## 6. Outputs

A task has either **one unnamed** output (`output`) or **several named** ones
(`outputs`). Both at once is an error.

### One output

```yaml
output:
  type: list[path]
  description: Raw files without a timeline entry
```

stdout or the LLM answer is parsed directly into `type`. The result is
`outputs["result"]`, and `steps.<id>.output` refers to it.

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

The output must then be a **JSON object with exactly these keys**; every value
is parsed by its type.

Script example:

```bash
python3 "$TASK_DIR/create_summary.py" "$TASK_INPUT_RAW_FILE"
# stdout: {"summary": "timeline/.../x.md", "issues": ["link missing"]}
```

Prompt/agent example (at the end of the body):

```text
Answer with JSON only, without code fences:
{"category": "...", "confidence": 0}
```

All declared outputs are mandatory. A missing or extra key fails the task.

> **Referencing named outputs:** use `steps.<id>.outputs.<name>` in a
> workflow. `steps.<id>.output` is the single unnamed `output:` form. Always
> address named outputs by name, even when there is only one.

### Output types

`none`, `str`, `path`, `int`, `bool`, `list[path]`, `list[str]`, `json`.

`none` only makes sense for `output` (names outputs need a real type). A task
without `output`/`outputs` returns an empty result.

### Parsing

| Type | one output (`output`) | named outputs (`outputs`) |
|---|---|---|
| `none` | content irrelevant; only success counts | not allowed |
| `str` | trimmed text | JSON string |
| `path` | trimmed text, treated as a path | JSON string |
| `int` / `bool` | parsed | JSON number / boolean |
| `list[path]` / `list[str]` | JSON array, otherwise one trimmed line per item | JSON array |
| `json` | JSON | JSON |

With `outputs`, JSON always wins; line lists only exist for a single output.

One surrounding triple-backtick code fence (with an optional language tag) and
surrounding blank lines are removed. That is **normalisation, not repair**:
missing keys, broken JSON or extra prose still fail the task.

### The `parser:` field

`parser` (default `auto`) picks how the raw text is mapped onto the declared
outputs. `auto` and `json` behave as described above. The other two map
positional text onto **named** outputs — for agents/prompts that naturally
answer in lines (status token, one-sentence reason, then one item per line)
instead of JSON:

```yaml
outputs:
  status:
    type: str
    values: [erledigt, nicht_relevant, duplikat, klaeren]
  reason:
    type: str
  files:
    type: list[path]
parser: lines
```

| Parser | Mapping | Rules |
|---|---|---|
| `lines` | one output per line, in declaration order | every scalar consumes exactly one line; a list output (only allowed last) consumes all remaining lines, possibly none; with no list the line count must match exactly |
| `csv` | one CSV row, one field per output | exactly one row and exactly one field per output; quoting is honoured; list outputs are not supported |
| `kv` | `key: value` lines, matched by key name | `key=value` also accepted; keys are case-insensitive and order-free; every declared key must appear exactly once (value may be empty); unknown/duplicate keys fail; list outputs are not supported |

`lines`, `csv` and `kv` require named `outputs` (a single `output` is an error).
Each line/field is trimmed of surrounding whitespace and backticks and then
parsed by its declared type (`int`, `bool`, `json` included).

An output may declare `values:` — an enum of allowed strings for
`str`/`path`/`list[str]`/`list[path]` outputs. Matching is case-insensitive
and the canonical declared spelling is returned; anything else fails the
task with `expected one of ...`. This validates the *shape* of the answer;
domain rules (does the named file exist? is the status consistent with the
file list?) stay in a downstream script, as before.

### Correcting unparsable agent results (`corrections:`)

For `agent` tasks, `corrections: N` lets the engine ask the **same child
session** to fix an unparsable reply instead of failing (or blindly
re-running the whole body via step `retry`): the parse stage sends the child
the parse error, its previous answer and a generated format description, and
the child replies again with `final_result`; the follow-up is parsed again.
Each attempt consumes one correction; when they run out, the task fails with
the last parse error as usual. Only parse/shape errors trigger this — an
empty result, `max_turns_reached` or a failed body still fail immediately.

```yaml
type: agent
corrections: 1
outputs:
  status:
    type: str
    values: [erledigt, nicht_relevant, duplikat, klaeren]
  reason:
    type: str
  files:
    type: list[path]
parser: lines
```

The correction message tells the agent not to repeat file writes or other
changes it already made — only the reply text should change. That is an
instruction, not a guarantee: only enable `corrections` on tasks whose side
effects are idempotent or where re-doing them is harmless. `prompt` and
`script` tasks have no correction loop (a prompt is a single cheap call and
simply repeats via step `retry`); setting `corrections > 0` there is a
validation error.

For `prompt` and `agent`, end the body with an explicit return instruction:

```text
At the end, print only the path of the created file.
```

`invoke_task` does **not** append a return instruction. The body owns its
output contract.

---

## 7. Script tasks

The body is a complete script. By default it runs with bash; `shell: python3`
runs the body as Python. Short things go inline; longer logic goes in a file
next to `task.md` and is called from the body.

```markdown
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

Inline Python:

```markdown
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
- `shell`: `bash` (default), `zsh`, `sh`, `python3`.
- `bash`/`zsh` get `-euo pipefail`; `sh` gets `-eu`. `python3` gets no flags;
  a non-zero exit code signals failure.
- Working directory: `workspace` (default) or `task` (`cwd: task`).
- stdout is the result, stderr is the log.
- Exit code ≠ 0 → the task fails.
- Shell interpreters allow pipes, redirects, loops and `&&`.
- stdin is empty and closed. Inputs arrive only via `TASK_INPUT_*`.

### How the body runs

The body is written to a temporary file and started with the chosen
interpreter (not as a `-c` snippet):

- `bash`/`zsh`/`sh`: `$0` is the temp file; `TASK_DIR` is still the real task
  folder.
- `python3`: `__file__` points at the temp file. To import from the task
  folder, use `sys.path.insert(0, os.environ["TASK_DIR"])`.

### Inputs in the script body

| Variable | Content |
|---|---|
| `TASK_INPUT_<NAME>` | the input value, name uppercased |
| `WORKSPACE_ROOT` | absolute path to the workspace root |
| `TASK_DIR` | absolute path to the task folder |
| `TASK_ID` | the definition id |

Value rendering:

| Type | Rendering |
|---|---|
| `str`, `path`, `int` | unchanged as text |
| `bool` | `true` / `false` |
| `list[path]`, `list[str]` | one item per line |
| `json` | JSON text |

```bash
while IFS= read -r file; do
  [ -n "$file" ] && python3 "$TASK_DIR/ingest.py" "$file"
done <<< "$TASK_INPUT_FILES"
```

**Why no `{{placeholder}}` in a script body?** A script already has variables
and quoting. Two substitution mechanisms would be error-prone, and this way
the body stays a normal script you can test on its own.

### Inline or file?

| Situation | Place |
|---|---|
| One command, a few flags | inline in the body |
| `mkdir`, `cp`, `rm`, a small loop | inline in the body |
| Parse arguments, process JSON, tests | a file next to `task.md` |
| Reuse by other tasks | a file next to `task.md` |

---

## 8. Prompt tasks

```markdown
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
- The body is a **Jinja2 template** rendered with the inputs.
- Variables use the **bare input name** (`{{ text }}`), plus the reserved names
  (`{{ workspace_root }}`, `{{ task_dir }}`, `{{ task_id }}`).
- Unknown variables and template syntax errors are rejected before dispatch.
  `{% include %}`, `{% import %}` and `{% extends %}` are not allowed.
- For literal template syntax (an example prompt, a code snippet), use a raw
  block: `{% raw %}{{ example }}{% endraw %}`.

### Control flow in a body

`prompt` and `agent` bodies may branch and loop over their inputs:

````markdown
---
type: agent
inputs:
  mode:
    type: str
    default: full
  files:
    type: list[path]
---
{% if mode == 'full' %}
Review every file:
{% for f in files %}
- {{ f }}
{% endfor %}
{% else %}
Only summarise the change set.
{% endif %}
````

- Standard Jinja syntax: `{{ }}` output, `{% %}` statements, `{# #}` comments.
- `loop.index`, `loop.first`, `{% set %}` and Jinja filters are available.
- This only shapes the **text** that is dispatched. A body conditional cannot
  prevent the task from running; use `when:` in the workflow for that.

---

## 9. Agent tasks

```markdown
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
Finish by calling final_result with the path of the new file.
```

- A fresh child agent session with tools, working directory = workspace root.
- The body is a Jinja2 template (same rules as a prompt body), rendered into
  the instruction. It must be **self-contained**, because the child sees
  nothing of the caller's chat and steps share no context with each other.
- Optional: `model`, `tools`, `max_steps`, `agent`.
- The child inherits the run session's **model and routing policy** (`aimodel`,
  route pin/target/failover/wait/constraints, local-only, key/rate-limit
  policy, reasoning effort/precision/thinking). Everything else — tools,
  access, limits, prompts — still comes from the step's own agent. This applies
  even when the step names a different `agent:`, so `model: default` always
  means "the model the run was started with".
- The engine prepends a short contract telling the agent that nobody reads chat
  output and that it must finish with the `final_result` tool.
- The parser reads the child's authoritative `final_result`; plain assistant
  text is a fallback.

### `agent`, `tools`, `model`, `max_steps`

| Field | Behaviour |
|---|---|
| `agent` | name of the subagent to spawn. Default: the calling session's agent. |
| `tools` | `agent` only. Absent = inherit the agent's tool set; `[]` = no tools. Uses the same allowlist syntax as agent manifests, including wildcards (e.g. `filesystem-read.*`). |
| `model` | v1 accepts only `default` (= the run session's model and routing policy, inherited by every step). |
| `max_steps` | maps to the child session's turn limit. |

`tools` is the only restriction for now. Explicit write boundaries may come
later; until then the prompt and the workspace rules apply.

---

## 10. Validation and errors

Checked before dispatch (`validate_task`):

- `type` is known,
- input names match `[a-z][a-z0-9_]*`, are not reserved, have a known type,
- defaults coerce to their declared type,
- at most one of `output`/`outputs`,
- output types are known; named outputs use a real type,
- `parser` is `auto`/`json`/`lines`/`csv`/`kv` and fits the outputs
  (`lines`/`csv`/`kv` need named outputs; a list must be last for `lines` and
  is rejected for `csv`/`kv`),
- `values:` enums are non-empty, unique, and only on textual outputs,
- `corrections` is an integer ≥ 0 and only set (> 0) on `agent` tasks,
- `timeout` is an integer ≥ 0 (`0` = no timeout),
- `script`: `shell` and `cwd` are valid; `model`/`tools`/`max_steps` are not set,
- `prompt`/`agent`: `shell` and `cwd` are not set; `tools` is not set on
  `prompt`; `model` is `default`; `max_steps` ≥ 1,
- prompt/agent body templates compile, reference only declared inputs or
  reserved names, and do not include/import/extend another template,
- the body is not empty.

| Situation | Behaviour |
|---|---|
| `task.md` missing or both definition files | error before dispatch |
| unknown task type | error before dispatch |
| required input missing | error before dispatch |
| unknown input | error before dispatch |
| unknown template variable or syntax error | error before dispatch |
| `output` and `outputs` together | error before dispatch |
| reserved name declared as input | error before dispatch |
| script exit ≠ 0 | `ok=False`, stderr in the error |
| step timeout | `ok=False` |
| output not parsable | `ok=False` |
| LLM/agent returns nothing | `ok=False` |

Definition errors raise. Runtime errors land in the `TaskResult`, so a workflow
can apply `retry` or `on_error`. Invalid JSON is **not** repaired
automatically; retrying the task is the only remedy.

---

## 11. Complete examples

### Script with a helper file

`workflows/timeline/find_unlinked_raw_files/task.md`:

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
  description: Raw files without a timeline entry
---
python3 "$TASK_DIR/get_unlinked_raw_files.py" "$WORKSPACE_ROOT" "$TASK_INPUT_LIMIT"
```

### Prompt with named outputs

```markdown
---
type: prompt
inputs:
  message:
    type: str
    description: Email body
outputs:
  category:
    type: str
    description: invoice | request | newsletter | internal_note | other
  confidence:
    type: int
    description: 0-100
---
Classify the message.

{{message}}

Answer with JSON only, without code fences:
{"category": "...", "confidence": 0}
```

### Agent that writes a file

```markdown
---
type: agent
title: Create timeline summary
description: Turns a raw file into a timeline entry.
inputs:
  raw_file:
    type: path
    description: Path to the raw file
    required: true
output:
  type: path
  description: Path of the created timeline entry
max_steps: 40
tools: [filesystem-read.*, filesystem-write.*, execution.shell]
---
Read {{raw_file}} and create a timeline entry under timeline/<year>/<month>/<day>/.
Follow the existing timeline conventions. Never modify files under raw/.
Finish by calling final_result with the path of the new file.
```
