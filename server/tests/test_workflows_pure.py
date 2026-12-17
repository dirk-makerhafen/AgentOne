"""Pure tests for the workflow layer: parsing, validation, references, types.

No database and no scheduler — these cover the authoring contract from
``docs/workflows/task-format.md`` and ``docs/workflows/workflow-format.md``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from runtime.workflows import expressions, references, templating, types, validate
from runtime.workflows.definitions import TaskDef
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.parser import load_definition, parse_workflow_file


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def write_task(folder: Path, frontmatter: str, body: str = "Do the thing.") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "task.md"
    path.write_text(f"---\n{frontmatter.strip()}\n---\n{body}\n", encoding="utf-8")
    return path


def write_workflow(folder: Path, frontmatter: str, steps: str, prose: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "workflow.md"
    path.write_text(
        f"---\n{frontmatter.strip()}\n---\n{prose}\n\n```yaml\n{steps.strip()}\n```\n",
        encoding="utf-8",
    )
    return path


def make_task(tmp_path: Path, name: str, frontmatter: str, body: str = "Do it.") -> TaskDef:
    folder = tmp_path / "workflows" / name
    write_task(folder, frontmatter, body)
    definition = load_definition(folder)
    definition.id = name
    return definition


def fake_resolver(mapping):
    def resolve(target_id: str):
        if target_id not in mapping:
            raise WorkflowValidationError(f"unknown target {target_id}")
        return mapping[target_id]

    return resolve


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def test_parse_task_inputs_and_output(tmp_path):
    folder = tmp_path / "workflows" / "timeline" / "summary_create"
    write_task(
        folder,
        """
type: agent
title: Create entry
description: Turns a raw file into a timeline entry.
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
output:
  type: path
  description: Created file
""",
    )
    definition = load_definition(folder)
    assert definition.type == "agent"
    assert definition.id == "timeline/summary_create"
    assert definition.inputs["raw_file"].required is True
    assert definition.inputs["limit"].default == 50
    assert definition.inputs["limit"].required is False
    assert definition.output.type == "path"
    validate.validate_task(definition)


def test_parse_named_outputs_and_rejects_output_together(tmp_path):
    folder = tmp_path / "workflows" / "x" / "y"
    write_task(
        folder,
        """
type: prompt
outputs:
  summary:
    type: path
    description: file
  issues:
    type: list[str]
    description: problems
""",
    )
    definition = load_definition(folder)
    assert set(definition.outputs) == {"summary", "issues"}
    assert definition.has_exactly_one_output is False

    write_task(
        folder,
        """
type: prompt
output:
  type: str
outputs:
  a:
    type: str
""",
    )
    with pytest.raises(WorkflowValidationError):
        load_definition(folder)


def test_folder_with_both_files_is_rejected(tmp_path):
    folder = tmp_path / "workflows" / "a" / "b"
    write_task(folder, "type: prompt")
    (folder / "workflow.md").write_text("---\ntype: workflow\n---\n", encoding="utf-8")
    with pytest.raises(DefinitionError):
        load_definition(folder)


def test_workflow_requires_exactly_one_steps_block(tmp_path):
    folder = tmp_path / "workflows" / "a" / "b"
    path = write_workflow(
        folder,
        "type: workflow\noutputs:\n  out:\n    type: str\n    from: \"{{ steps.one.output }}\"",
        "steps:\n  - id: one\n    task: a/one",
    )
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text + "\n```yaml\nsteps:\n  - id: two\n    task: a/one\n```\n", encoding="utf-8"
    )
    with pytest.raises(WorkflowValidationError):
        parse_workflow_file(path, "a/b")

    path.write_text(text, encoding="utf-8")
    definition = parse_workflow_file(path, "a/b")
    assert [step.id for step in definition.steps] == ["one"]


def test_workflow_without_steps_block_is_rejected(tmp_path):
    folder = tmp_path / "workflows" / "a" / "b"
    folder.mkdir(parents=True)
    path = folder / "workflow.md"
    path.write_text("---\ntype: workflow\n---\njust prose\n", encoding="utf-8")
    with pytest.raises(WorkflowValidationError):
        parse_workflow_file(path, "a/b")


# ---------------------------------------------------------------------------
# workflow validation
# ---------------------------------------------------------------------------

def build_workflow(tmp_path, steps: str, frontmatter: str = "type: workflow", prose: str = ""):
    folder = tmp_path / "workflows" / "demo" / "run"
    path = write_workflow(folder, frontmatter, steps, prose=prose)
    return parse_workflow_file(path, "demo/run")


def base_tasks(tmp_path):
    find = make_task(
        tmp_path,
        "demo/find",
        """
type: script
output:
  type: list[path]
""",
        "echo x",
    )
    create = make_task(
        tmp_path,
        "demo/create",
        """
type: agent
inputs:
  raw_file:
    type: path
    description: raw
output:
  type: path
""",
        "Read {{raw_file}}",
    )
    report = make_task(
        tmp_path,
        "demo/report",
        """
type: script
inputs:
  results:
    type: list[path]
    description: results
output:
  type: str
""",
        "echo x",
    )
    return {"demo/find": find, "demo/create": create, "demo/report": report}


def test_valid_workflow_compiles_graph(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
  - id: report
    task: demo/report
    inputs:
      results: "{{ steps.create.output }}"
""",
    )
    validate.validate_workflow(definition, fake_resolver(tasks))
    create = definition.step_by_id("create")
    assert create.element_type == "path"
    assert definition.step_by_id("report").output_type == "str"


def test_defaults_apply_to_steps_that_do_not_override(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
defaults:
  retry:
    attempts: 3
    delay: 5
  on_error: continue
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    retry:
      attempts: 1
    inputs:
      raw_file: "x"
""",
    )
    validate.validate_workflow(definition, fake_resolver(tasks))
    find = definition.step_by_id("find")
    assert find.retry.attempts == 3
    assert find.retry.delay == 5
    assert find.on_error == "continue"
    create = definition.step_by_id("create")
    assert create.retry.attempts == 1
    assert create.retry.delay == 0
    assert create.on_error == "continue"


def test_defaults_do_not_apply_to_gates(tmp_path):
    definition = build_workflow(
        tmp_path,
        """
defaults:
  retry:
    attempts: 2
  on_error: continue
steps:
  - id: review
    gate:
      title: Review
      actions:
        - id: ok
          label: OK
""",
    )
    gate = definition.step_by_id("review")
    assert gate.retry.attempts == 1
    assert gate.on_error == "fail"


def test_duplicate_step_ids_are_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: find
    task: demo/find
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_relative_step_target_resolves_against_containing_workflow(tmp_path):
    """A sibling folder can be referenced by bare name; validation canonicalises it."""
    find = make_task(
        tmp_path,
        "demo/run/find",
        """
type: script
output:
  type: str
""",
        "echo x",
    )
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: find
""",
    )
    validate.validate_workflow(definition, fake_resolver({"demo/run/find": find}))
    assert definition.step_by_id("find").target == "demo/run/find"


def test_map_without_as_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    inputs:
      raw_file: "x"
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_on_error_continue_on_map_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    as: raw_file
    on_error: continue
    inputs:
      raw_file: "{{ raw_file }}"
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_unknown_step_input_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
    inputs:
      nope: 1
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_unknown_reference_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: report
    task: demo/report
    inputs:
      results: "{{ steps.ghost.output }}"
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_cycle_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: a
    task: demo/report
    needs: [b]
    inputs:
      results: []
  - id: b
    task: demo/report
    needs: [a]
    inputs:
      results: []
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_type_mismatch_is_rejected(tmp_path):
    tasks = base_tasks(tmp_path)
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: report
    task: demo/report
    inputs:
      results: "{{ steps.find.output }}"
""",
    )
    # Both are list[path], so this one is fine.
    validate.validate_workflow(definition, fake_resolver(tasks))

    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    inputs:
      raw_file: "{{ steps.find.output }}"
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver(tasks))


def test_gate_validation(tmp_path):
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: review
    gate:
      title: "Review"
      instructions: "Check it"
      actions:
        - id: approve
          label: "Approve"
""",
    )
    validate.validate_workflow(definition, fake_resolver({}))
    gate = definition.step_by_id("review")
    assert gate.reference_types()["outputs.decision"] == "str"


def test_gate_rejects_duplicate_actions_and_map(tmp_path):
    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: review
    gate:
      actions:
        - id: ok
          label: "OK"
        - id: ok
          label: "Again"
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver({}))

    definition = build_workflow(
        tmp_path,
        """
steps:
  - id: review
    gate:
      actions:
        - id: ok
          label: "OK"
    map: "{{ inputs.things }}"
    as: thing
""",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_workflow(definition, fake_resolver({}))


def test_gate_normalization_with_many_and_one_action():
    from runtime.workflows.definitions import GateAction, GateDef
    from runtime.workflows.gates import gate_call_kwargs, normalize_decision
    from runtime.user_questions import validate_questions

    actions = [
        GateAction(id=f"a{i}", label=f"Action {i}", description="")
        for i in range(6)
    ]
    gate = GateDef(title="Review amount 12.50", instructions="Check it", actions=tuple(actions))
    question = gate_call_kwargs(gate, "Review amount 12.50", "Check it", step_id="review")
    self_ok, reason = validate_questions(question["questions"], gate=True)
    assert self_ok, reason
    # The LLM-facing limits would reject six options.
    strict_ok, _ = validate_questions(question["questions"])
    assert strict_ok is False

    single = GateDef(title="OK?", actions=(GateAction(id="ok", label="OK"),))
    single_kwargs = gate_call_kwargs(single, "OK?", "", step_id="s")
    assert validate_questions(single_kwargs["questions"], gate=True)[0] is True
    assert validate_questions(single_kwargs["questions"])[0] is False

    decided = normalize_decision(
        question["questions"], question["actions"], {question["questions"][0]["question"]: "Action 3"},
        allow_free_text=False,
    )
    assert decided == {"decision": "a3", "comment": ""}
    free = normalize_decision(
        question["questions"], question["actions"],
        {question["questions"][0]["question"]: "needs a second opinion"},
        allow_free_text=True,
    )
    assert free == {"decision": None, "comment": "needs a second opinion"}


def test_task_validation_rules(tmp_path):
    folder = tmp_path / "workflows" / "a" / "b"
    write_task(folder, "type: script\nshell: perl")
    definition = load_definition(folder)
    definition.id = "a/b"
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(definition)

    write_task(
        folder,
        "type: script\ninputs:\n  workspace_root:\n    type: path\n    description: x",
        "echo hi",
    )
    definition = load_definition(folder)
    definition.id = "a/b"
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(definition)

    write_task(folder, "type: prompt\nmodel: gpt-4o", "Hi {{name}}")
    definition = load_definition(folder)
    definition.id = "a/b"
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(definition)


# ---------------------------------------------------------------------------
# references
# ---------------------------------------------------------------------------

def test_single_reference_keeps_type():
    value = "{{ steps.find.output }}"
    assert references.render(value, lambda expr: [1, 2, 3]) == [1, 2, 3]


def test_interpolation_renders_text():
    value = "File {{ raw_file }} at {{ workspace_root }}"
    rendered = references.render(
        value, lambda expr: {"raw_file": "a.md", "workspace_root": "/w"}[expr]
    )
    assert rendered == "File a.md at /w"


def test_escaped_braces_stay_literal():
    assert references.render(r"Literal \{{ x }} here", lambda expr: "NO") == "Literal {{ x }} here"


def test_unterminated_reference_raises():
    with pytest.raises(references.ReferenceError):
        references.split_template("broken {{ nope")


def test_parse_reference_shapes():
    ref = references.parse_reference("steps.summary_create.outputs.issues")
    assert ref.kind == "step"
    assert ref.step_id == "summary_create"
    assert ref.output_name == "issues"
    assert references.parse_reference("inputs.limit").kind == "input"
    with pytest.raises(references.ReferenceError):
        references.parse_reference("steps.x.y")


# ---------------------------------------------------------------------------
# templating (prompt/agent bodies)
# ---------------------------------------------------------------------------

def test_body_template_conditionals_and_loops():
    body = (
        "{% if mode == 'full' %}full{% else %}short{% endif %}:"
        "{% for f in files %}{{ f }}|{% endfor %}"
    )
    assert templating.render_body(body, {"mode": "full", "files": ["a", "b"]}) == "full:a|b|"
    assert templating.render_body(body, {"mode": "short", "files": []}) == "short:"


def test_body_template_preserves_value_rendering():
    body = "files={{ files }} none={{ nothing }}"
    rendered = templating.render_body(body, {"files": ["a.md"], "nothing": None})
    assert rendered == 'files=["a.md"] none='


def test_body_template_strict_undefined():
    with pytest.raises(WorkflowValidationError):
        templating.render_body("{{ nope }}", {})


def test_body_template_raw_block_keeps_braces():
    assert templating.render_body("{% raw %}{{ x }}{% endraw %}", {}) == "{{ x }}"


def test_body_template_validation(tmp_path):
    definition = make_task(
        tmp_path,
        "greet",
        "type: prompt\ninputs:\n  name:\n    type: str",
        "Hi {{ name }}{% if name %}!{% endif %}",
    )
    validate.validate_task(definition)

    unknown = make_task(
        tmp_path,
        "unknown",
        "type: prompt\ninputs:\n  name:\n    type: str",
        "{{ missing }}",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(unknown)

    prefixed = make_task(
        tmp_path,
        "prefixed",
        "type: prompt\ninputs:\n  name:\n    type: str",
        "{{ inputs.name }}",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(prefixed)

    broken = make_task(
        tmp_path,
        "broken",
        "type: prompt",
        "{% if name %}unterminated",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(broken)

    include = make_task(
        tmp_path,
        "include",
        "type: agent",
        "{% include 'other.md' %}",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(include)


def test_body_template_forbids_reserved_input_names(tmp_path):
    definition = make_task(
        tmp_path,
        "loop_input",
        "type: prompt\ninputs:\n  loop:\n    type: str",
        "{{ loop }}",
    )
    with pytest.raises(WorkflowValidationError):
        validate.validate_task(definition)


# ---------------------------------------------------------------------------
# expressions
# ---------------------------------------------------------------------------

def test_expression_comparison_and_logic():
    env = {"steps.check.outputs.status": "ok", "inputs.limit": 5}
    result = expressions.evaluate(
        "steps.check.outputs.status == 'ok' and inputs.limit >= 5", env.get
    )
    assert result is True
    assert expressions.evaluate("not (inputs.limit < 5)", env.get) is True
    assert expressions.evaluate("1 < inputs.limit <= 5", env.get) is True
    assert expressions.evaluate("1 < inputs.limit < 5", env.get) is False


def test_expression_rejects_calls_and_arithmetic():
    with pytest.raises(expressions.ExpressionError):
        expressions.evaluate("len(items) > 1", lambda expr: [])
    with pytest.raises(expressions.ExpressionError):
        expressions.evaluate("1 + 2", lambda expr: 1)


def test_expression_uses_python_truthiness():
    assert expressions.evaluate("'text'", lambda expr: "text") is True
    assert expressions.evaluate("''", lambda expr: "") is False
    assert expressions.evaluate("inputs.note", lambda expr: {}.get(expr)) is False
    assert expressions.evaluate("inputs.note", lambda expr: "yes") is True
    assert expressions.evaluate("inputs.items", lambda expr: []) is False
    assert expressions.evaluate("inputs.items", lambda expr: [1]) is True
    assert expressions.evaluate("inputs.meta", lambda expr: {}) is False
    assert expressions.evaluate("inputs.meta", lambda expr: {"a": 1}) is True
    assert expressions.evaluate("inputs.count", lambda expr: 0) is False
    assert expressions.evaluate("inputs.count", lambda expr: 3) is True
    assert expressions.evaluate("null", lambda expr: None) is False


def test_expression_logic_short_circuits_and_returns_operands():
    calls: list[str] = []

    def resolve(path: str):
        calls.append(path)
        return {"inputs.a": "first", "inputs.b": "", "inputs.c": "last"}[path]

    assert expressions.evaluate("inputs.a or inputs.b", resolve) is True
    assert calls == ["inputs.a"]
    calls.clear()
    assert expressions.evaluate("inputs.b and inputs.a", resolve) is False
    assert calls == ["inputs.b"]
    calls.clear()
    assert expressions.evaluate("(inputs.a or inputs.c) == 'first'", resolve) is True
    assert calls == ["inputs.a"]
    calls.clear()
    assert expressions.evaluate("(inputs.b or inputs.c) == 'last'", resolve) is True
    assert calls == ["inputs.b", "inputs.c"]
    assert expressions.evaluate("not inputs.b and inputs.c", resolve) is True


# ---------------------------------------------------------------------------
# types
# ---------------------------------------------------------------------------

def test_parse_single_types():
    assert types.parse_single("  hello \n", "str") == "hello"
    assert types.parse_single("42", "int") == 42
    assert types.parse_single("true", "bool") is True
    assert types.parse_single('["a", "b"]', "list[str]") == ["a", "b"]
    assert types.parse_single("a\nb\n", "list[str]") == ["a", "b"]
    assert types.parse_single("```json\n{\"a\": 1}\n```", "json") == {"a": 1}


def test_parse_named_requires_exact_keys():
    text = '{"summary": "a.md", "issues": []}'
    assert types.parse_named(text, {"summary": "path", "issues": "list[str]"}) == {
        "summary": "a.md",
        "issues": [],
    }
    with pytest.raises(types.TypeMismatch):
        types.parse_named('{"summary": "a.md"}', {"summary": "path", "issues": "list[str]"})
    with pytest.raises(types.TypeMismatch):
        types.parse_named('{"summary": "a.md", "issues": []} ', {"summary": "path"})


def test_parse_lines_maps_positional_outputs():
    outputs = {
        "status": {"type": "str", "values": ["erledigt", "klaeren"]},
        "reason": "str",
        "files": "list[path]",
    }
    text = "erledigt\nNeue Bankverbindung ergänzt.\na/b.md\nc/d.md\n"
    assert types.parse_lines(text, outputs) == {
        "status": "erledigt",
        "reason": "Neue Bankverbindung ergänzt.",
        "files": ["a/b.md", "c/d.md"],
    }
    # The trailing list may be empty; fences/backticks are normalised away.
    fenced = "```text\n`klaeren`\n`Nachweis fehlt.`\n```"
    assert types.parse_lines(fenced, outputs) == {
        "status": "klaeren",
        "reason": "Nachweis fehlt.",
        "files": [],
    }


def test_parse_lines_enum_is_canonical_and_checked():
    outputs = {"status": {"type": "str", "values": ["erledigt"]}}
    assert types.parse_lines("Erledigt", outputs) == {"status": "erledigt"}
    with pytest.raises(types.TypeMismatch, match="expected one of erledigt"):
        types.parse_lines("done", outputs)
    with pytest.raises(types.TypeMismatch, match="expected exactly 1 line"):
        types.parse_lines("erledigt\nextra", outputs)


def test_parse_csv_maps_one_row():
    outputs = {"name": "str", "count": "int", "ok": "bool"}
    assert types.parse_csv('"Bank, Deposit", 3, true', outputs) == {
        "name": "Bank, Deposit",
        "count": 3,
        "ok": True,
    }
    with pytest.raises(types.TypeMismatch, match="expected 3 field"):
        types.parse_csv("a, 3", outputs)
    with pytest.raises(types.TypeMismatch, match="exactly one row"):
        types.parse_csv("a, 3, true\nb, 1, false", outputs)
    with pytest.raises(types.TypeMismatch, match="not supported"):
        types.parse_csv("a", {"items": "list[str]"})


def test_parse_declared_dispatches_by_parser():
    named = {"status": "str", "files": "list[path]"}
    assert types.parse_declared("klaeren\n", parser="lines", outputs=named) == {
        "status": "klaeren",
        "files": [],
    }
    assert types.parse_declared('{"status": "x", "files": []}', outputs=named) == {
        "status": "x",
        "files": [],
    }
    # Plain type strings keep working (historical workflow_parse payloads).
    assert types.parse_declared("a\nb", output="list[path]") == {"result": ["a", "b"]}
    with pytest.raises(types.TypeMismatch, match="requires named"):
        types.parse_declared("a", parser="lines", output="str")
    with pytest.raises(types.TypeMismatch, match="unknown output parser"):
        types.parse_declared("a", parser="yaml")


def test_parser_and_values_in_task_frontmatter(tmp_path):
    definition = make_task(
        tmp_path,
        "demo/lines_task",
        """
type: agent
parser: lines
outputs:
  status:
    type: str
    values: [erledigt, klaeren]
  reason:
    type: str
  files:
    type: list[path]
""",
    )
    assert definition.parser == "lines"
    assert definition.outputs["status"].values == ("erledigt", "klaeren")
    assert definition.outputs["status"].payload() == {
        "type": "str",
        "values": ["erledigt", "klaeren"],
    }
    validate.validate_task(definition)


def test_parser_and_values_validation_rejects_bad_shapes(tmp_path):
    lines_with_single = make_task(
        tmp_path,
        "demo/bad_lines",
        """
type: prompt
parser: lines
output:
  type: str
""",
    )
    with pytest.raises(WorkflowValidationError, match="requires named"):
        validate.validate_task(lines_with_single)

    list_not_last = make_task(
        tmp_path,
        "demo/bad_list",
        """
type: prompt
parser: lines
outputs:
  files:
    type: list[path]
  status:
    type: str
""",
    )
    with pytest.raises(WorkflowValidationError, match="to be the last output"):
        validate.validate_task(list_not_last)

    enum_on_int = make_task(
        tmp_path,
        "demo/bad_enum",
        """
type: prompt
outputs:
  count:
    type: int
    values: [1, 2]
""",
    )
    with pytest.raises(WorkflowValidationError, match="only valid for"):
        validate.validate_task(enum_on_int)

    kv_with_list = make_task(
        tmp_path,
        "demo/bad_kv_list",
        """
type: prompt
parser: kv
outputs:
  items:
    type: list[str]
""",
    )
    with pytest.raises(WorkflowValidationError, match="does not support list output"):
        validate.validate_task(kv_with_list)

    unknown_parser = make_task(
        tmp_path,
        "demo/bad_parser",
        """
type: script
parser: yaml
output:
  type: str
""",
        body="echo hi",
    )
    with pytest.raises(WorkflowValidationError, match="unknown parser"):
        validate.validate_task(unknown_parser)


def test_timeout_defaults_to_zero_no_timeout(tmp_path):
    for task_type in ("prompt", "agent", "script"):
        definition = make_task(
            tmp_path,
            f"demo/timeout_{task_type}",
            f"type: {task_type}\noutput:\n  type: str",
            body="echo hi" if task_type == "script" else "Do it.",
        )
        assert definition.timeout == 0
        validate.validate_task(definition)

    explicit = make_task(
        tmp_path,
        "demo/timeout_explicit",
        "type: prompt\ntimeout: 0\noutput:\n  type: str",
    )
    assert explicit.timeout == 0
    validate.validate_task(explicit)

    negative = make_task(
        tmp_path,
        "demo/timeout_negative",
        "type: prompt\ntimeout: -5\noutput:\n  type: str",
    )
    with pytest.raises(WorkflowValidationError, match=">= 0"):
        validate.validate_task(negative)


def test_parse_kv_maps_by_key_name():
    outputs = {
        "status": {"type": "str", "values": ["beleg_entwurf", "klaeren"]},
        "belegart": "str",
        "datum": "str",
        "partner": "str",
    }
    text = (
        "status: beleg_entwurf\nbelegart: eingangsbeleg\n"
        "datum: 2026-01-02\npartner: Hamburger Sparkasse\n"
    )
    assert types.parse_kv(text, outputs) == {
        "status": "beleg_entwurf",
        "belegart": "eingangsbeleg",
        "datum": "2026-01-02",
        "partner": "Hamburger Sparkasse",
    }
    # `=` separator, any order, case-insensitive keys, empty values allowed.
    mixed = "PARTNER=\ndatum: 2026-01-02\nstatus=klaeren\nBelegart: "
    assert types.parse_kv(mixed, outputs) == {
        "status": "klaeren",
        "belegart": "",
        "datum": "2026-01-02",
        "partner": "",
    }
    # A value may itself contain `:` or `=`.
    with_colon = (
        "status: beleg_entwurf\nbelegart = sonstiges\ndatum: 2026-01-02\n"
        "partner: ACME: GmbH = Berlin"
    )
    assert types.parse_kv(with_colon, outputs)["partner"] == "ACME: GmbH = Berlin"


def test_parse_kv_rejects_shape_errors():
    outputs = {"status": "str", "partner": "str"}
    with pytest.raises(types.TypeMismatch, match="unknown key"):
        types.parse_kv("status: klaeren\npartsner: ACME", outputs)
    with pytest.raises(types.TypeMismatch, match="missing key"):
        types.parse_kv("status: klaeren", outputs)
    with pytest.raises(types.TypeMismatch, match="duplicate key"):
        types.parse_kv("status: klaeren\nStatus: klaeren\npartner: x", outputs)
    with pytest.raises(types.TypeMismatch, match="expected 'key: value'"):
        types.parse_kv("klaeren\npartner: x\nstatus: klaeren", outputs)
    with pytest.raises(types.TypeMismatch, match="not supported"):
        types.parse_kv("items: a", {"items": "list[str]"})


def test_describe_declared_formats():
    outputs = {
        "status": {"type": "str", "values": ["erledigt", "klaeren"]},
        "reason": "str",
        "files": "list[path]",
    }
    assert types.describe_declared("lines", outputs=outputs) == (
        "Line 1: status (str): one of erledigt, klaeren\n"
        "Line 2: reason (str)\n"
        "Lines 3+: files (list[path]): one item per line (zero or more lines)"
    )
    assert types.describe_declared(
        "csv", outputs={"name": "str", "count": "int"}
    ) == "One CSV row with 2 field(s): name (str), count (int)"
    assert types.describe_declared("kv", outputs=outputs) == (
        "'key: value' lines ('key=value' also accepted), one per key, "
        "exactly these keys (values may be empty):\n"
        "- status (str): one of erledigt, klaeren\n"
        "- reason (str)\n"
        "- files (list[path])"
    )
    assert "JSON object with exactly these keys" in types.describe_declared(
        "json", outputs=outputs
    )
    assert types.describe_declared(
        "auto", output={"type": "list[path]"}
    ) == "A single list[path] value: a JSON array or one item per line"


def test_corrections_field_validation(tmp_path):
    agent = make_task(
        tmp_path,
        "demo/correctable",
        "type: agent\ncorrections: 2\noutput:\n  type: str",
    )
    assert agent.corrections == 2
    validate.validate_task(agent)

    for task_type, body in (("prompt", "Do it."), ("script", "echo hi")):
        definition = make_task(
            tmp_path,
            f"demo/corrections_{task_type}",
            f"type: {task_type}\ncorrections: 1\noutput:\n  type: str",
            body=body,
        )
        with pytest.raises(WorkflowValidationError, match="only valid for agent"):
            validate.validate_task(definition)

    negative = make_task(
        tmp_path,
        "demo/corrections_negative",
        "type: agent\ncorrections: -1\noutput:\n  type: str",
    )
    with pytest.raises(WorkflowValidationError, match=">= 0"):
        validate.validate_task(negative)


def test_code_fence_only_stripped_once():
    text = "```json\n```json\n{}\n```\n```"
    with pytest.raises(types.TypeMismatch):
        types.parse_json(text)


def test_render_env_value():
    assert types.render_env_value(["a", "b"], "list[str]") == "a\nb"
    assert types.render_env_value(True, "bool") == "true"
    assert types.render_env_value({"a": 1}, "json") == '{"a": 1}'
