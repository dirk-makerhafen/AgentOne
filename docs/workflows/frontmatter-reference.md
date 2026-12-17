# Frontmatter and field reference

One-page lookup for every field the workflow layer understands. The narrative
version is in [task-format.md](task-format.md) and
[workflow-format.md](workflow-format.md).

Unknown frontmatter keys are ignored (`updated`, `tags`, `status`, …), so
Obsidian metadata is safe. Unknown **step** fields are a validation error.

---

## 1. `task.md` frontmatter

| Field | Type | Default | Applies to | Notes |
|---|---|---|---|---|
| `type` | string | — | required | `prompt` \| `agent` \| `script` |
| `title` | string | `""` | all | UI name |
| `description` | string | `""` | all | one sentence, UI |
| `inputs` | map | `{}` | all | see §4 |
| `output` | map | none | all | single unnamed output; `{type, description, values?}` |
| `outputs` | map | `{}` | all | named outputs; mutually exclusive with `output`; each entry `{type, description, values?}` |
| `parser` | string | `auto` | all | result mapping: `auto` \| `json` \| `lines` \| `csv` \| `kv` (see §6) |
| `corrections` | int ≥ 0 | `0` | `agent` only | attempts to have the same child session correct an unparsable reply; `> 0` on other types is an error |
| `timeout` | int ≥ 0 | `0` (no timeout) | all | seconds; `0` disables the limit |
| `cwd` | string | `workspace` | `script` | `workspace` \| `task` |
| `shell` | string | `bash` | `script` | `bash` \| `zsh` \| `sh` \| `python3` |
| `model` | string | `default` | `prompt`, `agent` | v1 accepts only `default` (= run session's model + routing) |
| `tools` | list or CSV string | inherited | `agent` | absent = inherit; `[]` = none |
| `max_steps` | int ≥ 1 | unset | `agent` | child session turn limit |
| `agent` | string | caller's agent | `agent` | subagent name to spawn |

Validation rules:

- `output` and `outputs` are mutually exclusive.
- `shell`/`cwd` are only valid on `script`.
- `model`/`max_steps` are only valid on `prompt`/`agent`; `tools` only on
  `agent`.
- A reserved name cannot be declared as an input.
- Input/output names match `[a-z][a-z0-9_]*`.
- Named outputs need a real type; `none` is allowed only for `output`.

`agent`, `tools` and `max_steps` are accepted only where the adapter uses them;
putting `tools` on a `prompt` task is rejected.

---

## 2. `workflow.md` frontmatter

| Field | Type | Default | Notes |
|---|---|---|---|
| `type` | string | — | must be `workflow` (used by the UI/catalog) |
| `title` | string | `""` | UI name |
| `description` | string | `""` | one sentence, UI |
| `inputs` | map | `{}` | same shape as tasks |
| `outputs` | map | `{}` | named outputs; every entry needs `from` |

`outputs.<name>`:

| Key | Required | Notes |
|---|---|---|
| `type` | yes | real type, not `none` |
| `description` | no | UI |
| `from` | **yes** | exactly one `{{ }}` expression |

A workflow has no `output` (singular) and no stdout. Without `outputs` the
result is empty. Reserved input names are `workspace_root`, `workflow_dir`,
`workflow_id`.

---

## 3. Step fields (`steps[]`)

Exactly one of `task`, `workflow`, `gate`.

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | string | — | required, unique, `[a-z][a-z0-9_]*` |
| `task` | string | — | task definition id |
| `workflow` | string | — | subworkflow definition id |
| `gate` | map | — | human decision, see §5 |
| `inputs` | map | `{}` | literals and `{{ }}` references |
| `map` | string | unset | exactly one reference to a list |
| `as` | string | — | required with `map`; element name |
| `concurrency` | int ≥ 1 | 1 | only with `map` |
| `needs` | list of ids | `[]` | ordering edge, no data |
| `when` | string | unset | one `{{ }}` truthiness expression |
| `retry` | map | `{attempts: 1, delay: 0}` | `{attempts, delay}` |
| `on_error` | string | `fail` | `fail` \| `continue` |
| `timeout` | int ≥ 0 | task's timeout | seconds; per item on `map`; `0` removes the task's limit for this step |

Kind restrictions:

- `map`, `as`, `concurrency` — only `task` and `workflow`.
- `retry`, `on_error`, `timeout` — only `task` and `workflow`.
- `needs`, `when`, `inputs` — all three kinds.
- A gate must not set `map`, `as`, `concurrency`, `retry`, `on_error` or
  `timeout`.
- `on_error: continue` is forbidden on a `map` step.
- `as` and `concurrency` without `map` are errors.

### `defaults` (inside the steps block)

| Field | Values | Notes |
|---|---|---|
| `retry` | `{attempts, delay}` | applies to every task/workflow step; a step replaces it |
| `on_error` | `fail` \| `continue` | applies to every task/workflow step; a step replaces it |

Only these two keys are allowed. `defaults` is not frontmatter. Gates are
exempt (they are never retried and cannot use `on_error`).

---

## 4. Input declarations

```yaml
inputs:
  name:
    type: str
    description: ...
    required: true
  other:
    type: int
    description: ...
    default: 50
```

| Key | Required | Notes |
|---|---|---|
| `type` | **yes** | see §6 |
| `description` | recommended | shown in the UI |
| `required` | no | absent = required; `true` = required |
| `default` | no | makes the input optional; must coerce to `type` |

- `required: true` plus `default` is an error.
- `required: false` without `default` yields `null`.
- Declared defaults are coerced at load/validation time.

Reserved (never declared):

| Name | Available in |
|---|---|
| `workspace_root` | tasks and workflows |
| `task_dir` | tasks (`{{ task_dir }}`, `$TASK_DIR`) |
| `task_id` | tasks (`{{ task_id }}`, `$TASK_ID`) |
| `workflow_dir` | workflows (`{{ workflow_dir }}`) |
| `workflow_id` | workflows (`{{ workflow_id }}`) |

---

## 5. Gate fields (`gate`)

```yaml
gate:
  title: ...
  instructions: ...
  allow_free_text: false
  actions:
    - id: approve
      label: Approve
      description: ...
```

| Field | Required | Notes |
|---|---|---|
| `title` | one of title/instructions | free text title |
| `instructions` | one of title/instructions | body text |
| `actions` | **yes** | at least one action |
| `actions[].id` | **yes** | unique; becomes `decision` |
| `actions[].label` | **yes** | button text |
| `actions[].description` | no | explanation |
| `allow_free_text` | no | default `false` |

Implicit gate outputs: `decision` (`str` or `null`) and `comment` (`str`).
`title`, `instructions`, `label` and `description` may contain `{{ }}` but may
only reference the gate's own `inputs`.

Gate steps also accept `inputs`, `needs` and `when`.

---

## 6. Types

| Type | JSON shape | Input parsing / coercion | Output parsing |
|---|---|---|---|
| `none` | `null` | not allowed | only for `output`; content irrelevant |
| `str` | string | text | trimmed text |
| `path` | string | text | trimmed text (no existence check) |
| `int` | integer | int, integral float/string | parsed integer |
| `bool` | boolean | bool, `"true"`/`"false"` | parsed boolean |
| `list[str]` | array of strings | array | JSON array, else one line per item |
| `list[path]` | array of strings | array | JSON array, else one line per item |
| `json` | any JSON | any | JSON |

Type compatibility for a reference feeding an input:

- equal types always fit,
- `json` fits anything and anything fits `json`,
- `str` and `path` are interchangeable,
- `list[str]` and `list[path]` are interchangeable.

`none` is not a valid input type and not a valid named output type.

### Output normalisation

- One surrounding Markdown code fence and surrounding blank lines are removed.
- That is normalisation, not repair: broken JSON, missing keys or extra prose
  still fail.
- With `outputs`, the text must be a JSON object with **exactly** the declared
  keys.
- With `output` and a list type, a JSON array wins; otherwise one trimmed line
  per item.
- `parser: lines` maps positional lines onto named outputs in declaration
  order (scalars: one line each; a trailing list: all remaining lines);
  `parser: csv` maps one CSV row onto named outputs; `parser: kv` maps
  `key: value` (or `key=value`) lines by key name — every declared key
  exactly once, values may be empty. All three require named `outputs`;
  without `parser` (or with `auto`/`json`) the JSON rules above apply.
- `values: [...]` on an output restricts `str`/`path`/`list[*]` results to
  that enum (case-insensitive match, canonical value returned).
- `corrections: N` (agent tasks only): an unparsable agent reply is sent back
  to the same child session with the parse error and the expected format;
  that reply is parsed again, up to N times, before the task fails.

---

## 7. Reference grammar

| Form | Meaning | Allowed where |
|---|---|---|
| `{{ inputs.name }}` | workflow input | workflow inputs, `when`, gate inputs, output `from` |
| `{{ steps.id.output }}` | single unnamed output | workflow step inputs, `when`, `map`, `from` |
| `{{ steps.id.outputs.name }}` | named output | same |
| `{{ element }}` | current `map` element | that step's `inputs` only |
| `{{ workspace_root }}` | workspace path | task bodies; workflow step inputs, `when`, gate inputs |
| `{{ task_dir }}`, `{{ task_id }}` | task folder / id | task bodies |
| `{{ workflow_dir }}`, `{{ workflow_id }}` | workflow folder / id | workflows |
| `{{ name }}` | bare declared input | `task.md` bodies only |

`prompt` / `agent` bodies are Jinja2 templates: they use the bare names above
plus `{% if %}` / `{% for %}` control flow, and cannot use `inputs.` or `steps.`
(those are workflow forms).

- A value that is **exactly one** reference keeps the referenced type.
- A reference inside larger text is interpolated as text and is only allowed
  for `str`, `path`, `json` targets (and gate texts).
- `\{{` renders a literal `{{` in workflow values and gate texts. Task bodies
  are Jinja2 templates; there literal template syntax uses
  `{% raw %}{{ ... }}{% endraw %}`.
- `when` and `map` must each be exactly one `{{ }}` expression.
- `when` on a `map` step is evaluated once and must not reference `as`.
- A workflow output's `from` must reference `steps.*` or `inputs.*`; reserved
  paths are for step inputs and conditions.

---

## 8. Result shape

```json
{
  "task": "timeline/ingest_raw_files",
  "type": "workflow",
  "ok": true,
  "output": ["timeline/2026/12/10/a.md"],
  "outputs": {"summaries": ["timeline/2026/12/10/a.md"]},
  "stdout": "",
  "stderr": "",
  "error": null,
  "failed_steps": [],
  "step_counts": {"succeeded": 4, "failed": 0, "skipped": 0, "cancelled": 0},
  "duration_s": 1.234
}
```

| Key | Present | Notes |
|---|---|---|
| `ok` | always | `false` when the run failed |
| `output` | always | mirrors `outputs.result` for a task using `output:`; equals the only output when a workflow declares exactly one |
| `outputs` | always | dict; `{"result": …}` for `output:` |
| `stdout` / `stderr` | always | script streams; answer text for prompt/agent |
| `error` | always | failure message or `null` |
| `failed_steps` | workflows | failed ids, including tolerated ones |
| `step_counts` | workflows | `succeeded`, `failed`, `skipped`, `cancelled` |
| `duration_s` | always | seconds, rounded |

`TaskResult.output` is `outputs.get("result")`; it is `None` when the task uses
named outputs. Use `outputs["name"]` for those.

---

## 9. Retry mapping

| Definition | Framework |
|---|---|
| `retry.attempts` | `max_retries = attempts - 1` |
| `retry.delay` | `retry_delay` in seconds |
| `concurrency` | `limit_per_instance_parallel_runs` on the item calls |
| `on_error: continue` | wrapper tolerates a 100% subtask error rate |
| `timeout` | `time_limit` override for the body call |

`attempts: 1` really disables retry; the compiler sets `max_retries`
explicitly so an inherited default cannot re-enable it.
