"""Schema and graph validation for workflow definitions.

Everything here runs **before** dispatch.  A definition that fails to validate
never produces a call — the error is an authoring error and is raised.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from runtime.workflows import expressions, references, templating
from runtime.workflows.definitions import (
    UNSET,
    Definition,
    InputSpec,
    StepDef,
    TaskDef,
    WorkflowDef,
)
from runtime.workflows.errors import DefinitionError, WorkflowValidationError
from runtime.workflows.types import PARSER_FORMATS, OUTPUT_TYPES, coerce_input, is_known

_ID_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

TASK_RESERVED = ("workspace_root", "task_dir", "task_id")
WORKFLOW_RESERVED = ("workspace_root", "workflow_dir", "workflow_id")

_SHELLS = ("bash", "zsh", "sh", "python3")
_CWDS = ("workspace", "task")
_ON_ERROR = ("fail", "continue")

#: Frontmatter keys the parser understands; anything else is ignored there, so
#: a typo (``ouputs:``) silently drops declarations.  Reported as a warning.
TASK_FRONTMATTER = frozenset(
    {
        "type",
        "title",
        "description",
        "inputs",
        "output",
        "outputs",
        "parser",
        "corrections",
        "timeout",
        "cwd",
        "shell",
        "model",
        "tools",
        "max_steps",
        "agent",
    }
)
WORKFLOW_FRONTMATTER = frozenset({"type", "title", "description", "inputs", "outputs"})

#: Types that are textually interchangeable (input type checking only).
_TEXT_LIKE = {"str", "path"}
_LIST_TYPES = {"list[str]", "list[path]"}

Resolver = Callable[[str], Definition]


def validate_definition_id(definition_id: str) -> None:
    """Check the ``<domain>/<name>`` id grammar."""
    if not definition_id:
        raise WorkflowValidationError("definition id is empty")
    for segment in definition_id.split("/"):
        if not _ID_SEGMENT_RE.match(segment):
            raise WorkflowValidationError(
                f"invalid definition id {definition_id!r}: segment {segment!r} "
                "must match [a-z0-9][a-z0-9_]*"
            )


def types_compatible(declared: str, produced: str) -> bool:
    """Whether an output of type *produced* may feed an input of *declared*."""
    if declared == produced or declared == "json" or produced == "json":
        return True
    if declared in _TEXT_LIKE and produced in _TEXT_LIKE:
        return True
    return declared in _LIST_TYPES and produced in _LIST_TYPES


# ---------------------------------------------------------------------------
# task.md
# ---------------------------------------------------------------------------

def validate_task(definition: TaskDef) -> None:
    """Validate a parsed ``task.md``."""
    validate_definition_id(definition.id)
    frontmatter = definition.frontmatter

    for name, spec in definition.inputs.items():
        if not _NAME_RE.match(name):
            raise WorkflowValidationError(f"{definition.file}: invalid input name {name!r}")
        if name in TASK_RESERVED:
            raise WorkflowValidationError(
                f"{definition.file}: {name!r} is a reserved name and cannot be an input"
            )
        if definition.type != "script" and name in templating.FORBIDDEN_INPUT_NAMES:
            raise WorkflowValidationError(
                f"{definition.file}: input name {name!r} cannot be used in a Jinja body"
            )
        if not is_known(spec.type) or spec.type == "none":
            raise WorkflowValidationError(
                f"{definition.file}: input {name!r} has unknown type {spec.type!r}"
            )
        if spec.default is not UNSET and spec.default is not None:
            try:
                coerce_input(spec.default, spec.type)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                raise WorkflowValidationError(
                    f"{definition.file}: default of input {name!r} is not a "
                    f"{spec.type}: {exc}"
                ) from exc

    if definition.output is not None and not is_known(definition.output.type):
        raise WorkflowValidationError(
            f"{definition.file}: unknown output type {definition.output.type!r}"
        )
    if definition.output is not None:
        _validate_output_values(definition.file, "output", definition.output.type,
                                definition.output.values)
    for name, spec in definition.outputs.items():
        if not _NAME_RE.match(name):
            raise WorkflowValidationError(f"{definition.file}: invalid output name {name!r}")
        if spec.type not in OUTPUT_TYPES:
            raise WorkflowValidationError(
                f"{definition.file}: output {name!r} has invalid type {spec.type!r} "
                "(named outputs need a real type, not none)"
            )
        _validate_output_values(definition.file, name, spec.type, spec.values)
    _validate_parser(definition)
    if definition.corrections < 0:
        raise WorkflowValidationError(
            f"{definition.file}: corrections must be an integer >= 0"
        )
    if definition.corrections and definition.type != "agent":
        raise WorkflowValidationError(
            f"{definition.file}: 'corrections' is only valid for agent tasks "
            f"(got {definition.type!r}); prompt/script tasks repeat via step retry"
        )

    if not isinstance(definition.timeout, int) or definition.timeout < 0:
        raise WorkflowValidationError(
            f"{definition.file}: timeout must be an integer >= 0 (0 = no timeout)"
        )

    if definition.type == "script":
        if definition.cwd not in _CWDS:
            raise WorkflowValidationError(
                f"{definition.file}: cwd must be workspace or task (got {definition.cwd!r})"
            )
        if definition.shell not in _SHELLS:
            raise WorkflowValidationError(
                f"{definition.file}: shell must be one of {', '.join(_SHELLS)}"
            )
        for forbidden in ("model", "tools", "max_steps"):
            if forbidden in frontmatter:
                raise WorkflowValidationError(
                    f"{definition.file}: {forbidden!r} is only valid for prompt/agent tasks"
                )
        return

    for forbidden in ("shell", "cwd"):
        if frontmatter.get(forbidden) not in (None, ""):
            raise WorkflowValidationError(
                f"{definition.file}: {forbidden!r} is only valid for script tasks"
            )
    if definition.type == "prompt" and "tools" in frontmatter:
        raise WorkflowValidationError(
            f"{definition.file}: 'tools' is only valid for agent tasks"
        )
    if definition.max_steps is not None and definition.max_steps < 1:
        raise WorkflowValidationError(
            f"{definition.file}: max_steps must be an integer >= 1"
        )
    if definition.model != "default":
        raise WorkflowValidationError(
            f"{definition.file}: model must be 'default' in v1 (got {definition.model!r})"
        )
    _validate_task_placeholders(definition)


def _validate_output_values(path: Any, name: str, type_name: str,
                            values: tuple[str, ...]) -> None:
    """Check one ``values:`` enum: textual types only, non-empty, unique."""
    if not values:
        return
    if type_name not in ("str", "path", "list[str]", "list[path]"):
        raise WorkflowValidationError(
            f"{path}: output {name!r} 'values' is only valid for "
            f"str/path/list outputs (got {type_name!r})"
        )
    seen: set[str] = set()
    for value in values:
        if not value:
            raise WorkflowValidationError(
                f"{path}: output {name!r} 'values' must not contain empty entries"
            )
        if value.casefold() in seen:
            raise WorkflowValidationError(
                f"{path}: output {name!r} 'values' contains duplicate {value!r}"
            )
        seen.add(value.casefold())


def _validate_parser(definition: TaskDef) -> None:
    """Check the ``parser:`` format against the declared outputs."""
    path = definition.file
    fmt = definition.parser
    if fmt not in PARSER_FORMATS:
        raise WorkflowValidationError(
            f"{path}: unknown parser {fmt!r} "
            f"(expected one of {', '.join(PARSER_FORMATS)})"
        )
    if fmt not in ("lines", "csv", "kv"):
        return
    if definition.single_output or not definition.outputs:
        raise WorkflowValidationError(
            f"{path}: parser {fmt!r} requires named 'outputs', "
            "not a single 'output'"
        )
    items = list(definition.outputs.items())
    if fmt == "lines":
        for name, spec in items[:-1]:
            if spec.type in _LIST_TYPES:
                raise WorkflowValidationError(
                    f"{path}: parser 'lines' requires the list output "
                    f"{name!r} to be the last output"
                )
    else:  # csv / kv: scalar fields only
        for name, spec in items:
            if spec.type in _LIST_TYPES:
                raise WorkflowValidationError(
                    f"{path}: parser {fmt!r} does not support list output "
                    f"{name!r} (use lines or json)"
                )


def _validate_task_placeholders(definition: TaskDef) -> None:
    allowed = set(definition.inputs) | set(TASK_RESERVED)
    templating.validate_body(definition.body, allowed, name=str(definition.file))


# ---------------------------------------------------------------------------
# workflow.md
# ---------------------------------------------------------------------------

def target_candidates(definition: WorkflowDef, target: str) -> list[str]:
    """Absolute-id candidates for a step target, most specific first.

    A target may be given relative to the containing workflow: a step in
    ``<domain>/<workflow>`` can reference a sibling definition folder with
    just ``<name>`` (or ``sub/<name>``) instead of the full id.  The raw
    target is tried first (backwards compatibility), then the target
    joined onto the containing workflow's id.
    """
    raw = (target or "").strip()
    candidates = [raw] if raw else []
    rel = raw[2:] if raw.startswith("./") else raw
    if definition.id and rel:
        joined = f"{definition.id}/{rel}"
        if joined not in candidates:
            candidates.append(joined)
    return candidates


def _resolve_step_target(
    definition: WorkflowDef, step: StepDef, resolve: Resolver
) -> Definition | None:
    """Resolve a step target, canonicalising ``step.target`` to its id."""
    for candidate in target_candidates(definition, step.target or ""):
        try:
            target = resolve(candidate)
        except (DefinitionError, WorkflowValidationError):
            continue
        if target is not None:
            if target.id:
                step.target = target.id
            return target
    return None


def validate_workflow(definition: WorkflowDef, resolve: Resolver) -> None:
    """Validate a parsed ``workflow.md``.

    *resolve* maps a task/workflow id to its parsed definition so input names,
    output names and types can be checked before dispatch.
    """
    validate_definition_id(definition.id)
    if "output" in definition.frontmatter:
        raise WorkflowValidationError(
            f"{definition.file}: a workflow uses 'outputs', not 'output'"
        )
    _validate_inputs(definition.file, definition.inputs, WORKFLOW_RESERVED)

    step_ids: dict[str, StepDef] = {}
    for step in definition.steps:
        if not _NAME_RE.match(step.id):
            raise WorkflowValidationError(
                f"{definition.file}: invalid step id {step.id!r}"
            )
        if step.id in step_ids:
            raise WorkflowValidationError(
                f"{definition.file}: duplicate step id {step.id!r}"
            )
        step_ids[step.id] = step

    for step in definition.steps:
        if step.kind == "gate":
            _validate_gate_shape(definition, step)
            continue
        target = _resolve_step_target(definition, step, resolve)
        if target is None:
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} cannot resolve {step.target!r}"
            )
        step.target_kind = target.kind
        step.output_types = dict(target.output_types)
        step.single_output = target.has_exactly_one_output
        step.output_type = target.output_type
        _validate_step_shape(definition, step)

    _resolve_map_elements(definition, step_ids)

    for step in definition.steps:
        if step.kind == "gate":
            _validate_gate(definition, step, step_ids)
            continue
        target = resolve(step.target or "")
        _validate_step_inputs(definition, step, target, step_ids)
    _validate_step_needs(definition, step_ids)
    _validate_when(definition, step_ids)
    _validate_graph(definition, step_ids)
    _validate_workflow_outputs(definition, step_ids)


# ---------------------------------------------------------------------------
# warnings (non-fatal authoring issues)
# ---------------------------------------------------------------------------

def warnings_for(definition: Definition) -> list[str]:
    """Non-fatal authoring problems; a definition with warnings still runs.

    Catches mistakes that the parser tolerates: unknown frontmatter keys (a
    typo drops the declaration silently) and declared inputs that nothing uses.
    """
    warnings: list[str] = []
    known = TASK_FRONTMATTER if isinstance(definition, TaskDef) else WORKFLOW_FRONTMATTER
    for key in sorted(definition.frontmatter):
        if key not in known:
            warnings.append(f"unknown frontmatter key {key!r}")
    used = _used_input_names(definition)
    if used is not None:
        for name in definition.inputs:
            if name not in used:
                warnings.append(f"input {name!r} is declared but never used")
    return warnings


def _used_input_names(definition: Definition) -> set[str] | None:
    """Input names a definition demonstrably uses, or ``None`` when unknown.

    Script bodies read inputs from the environment, so they cannot be checked.
    """
    used: set[str] = set()
    if isinstance(definition, TaskDef):
        if definition.type not in ("prompt", "agent"):
            return None
        return templating.used_names(definition.body)
    for step in definition.steps:
        _collect_input_refs(step.inputs, used, plain_names=False)
        if step.map_template:
            _collect_input_refs(step.map_template, used, plain_names=False)
        if step.when:
            _collect_when_inputs(step.when, used)
    for binding in definition.outputs.values():
        _collect_input_refs(binding.from_expr, used, plain_names=False)
    return used


def _collect_input_refs(value: Any, used: set[str], *, plain_names: bool = True) -> None:
    try:
        found = references.template_references(value)
    except references.ReferenceError:
        return
    for expression in found:
        try:
            ref = references.parse_reference(expression)
        except references.ReferenceError:
            continue
        if ref.kind == "input" or (plain_names and ref.kind == "name"):
            used.add(ref.name)


def _collect_when_inputs(value: str, used: set[str]) -> None:
    try:
        expression = references.single_expression(value, "when")
        paths = expressions.references(expression)
    except (references.ReferenceError, expressions.ExpressionError):
        return
    for path in paths:
        if path.startswith("inputs."):
            used.add(path.split(".", 1)[1])


def _validate_inputs(
    path: Any, inputs: dict[str, InputSpec], reserved: tuple[str, ...]
) -> None:
    for name, spec in inputs.items():
        if not _NAME_RE.match(name):
            raise WorkflowValidationError(f"{path}: invalid input name {name!r}")
        if name in reserved:
            raise WorkflowValidationError(
                f"{path}: {name!r} is a reserved name and cannot be an input"
            )
        if not is_known(spec.type) or spec.type == "none":
            raise WorkflowValidationError(
                f"{path}: input {name!r} has unknown type {spec.type!r}"
            )
        if spec.default is not UNSET and spec.default is not None:
            try:
                coerce_input(spec.default, spec.type)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                raise WorkflowValidationError(
                    f"{path}: default of input {name!r} is not a {spec.type}: {exc}"
                ) from exc


def _validate_timeout(path: Any, timeout: int | None) -> None:
    if timeout is not None and (not isinstance(timeout, int) or timeout < 0):
        raise WorkflowValidationError(
            f"{path}: timeout must be an integer >= 0 (0 = no timeout)"
        )


def _validate_step_shape(definition: WorkflowDef, step: StepDef) -> None:
    path = definition.file
    if step.on_error not in _ON_ERROR:
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} on_error must be fail or continue"
        )
    if step.retry.attempts < 1:
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} retry.attempts must be >= 1"
        )
    if step.retry.delay < 0:
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} retry.delay must be >= 0"
        )
    _validate_timeout(path, step.timeout)
    if not step.is_map:
        if step.as_name:
            raise WorkflowValidationError(
                f"{path}: step {step.id!r} has 'as' without 'map'"
            )
        if step.concurrency != 1:
            raise WorkflowValidationError(
                f"{path}: step {step.id!r} sets concurrency without 'map'"
            )
        return
    if not step.as_name:
        raise WorkflowValidationError(f"{path}: step {step.id!r} has 'map' but no 'as'")
    if not _NAME_RE.match(step.as_name):
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} 'as' must match [a-z][a-z0-9_]*"
        )
    if step.on_error == "continue":
        raise WorkflowValidationError(
            f"{path}: 'on_error: continue' is not allowed on map step {step.id!r}; "
            "let the task return its own error value"
        )
    if step.concurrency < 1:
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} concurrency must be an integer >= 1"
        )


def _resolve_map_elements(definition: WorkflowDef, step_ids: dict[str, StepDef]) -> None:
    """Fill ``step.element_type`` for every ``map`` step."""
    for step in definition.steps:
        if not step.is_map:
            continue
        expression = references.single_expression(
            step.map_template or "", f"{definition.file}: step {step.id!r} map"
        )
        produced = _reference_type(definition, step_ids, expression)
        if produced is None:
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} map references unknown "
                f"{{{{{expression}}}}}"
            )
        if not produced.startswith("list["):
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} map expects a list, "
                f"{{{{{expression}}}}} is {produced}"
            )
        step.element_type = produced[5:-1]


def _validate_step_inputs(
    definition: WorkflowDef,
    step: StepDef,
    target: Definition,
    step_ids: dict[str, StepDef],
) -> None:
    path = definition.file
    declared = target.inputs
    unknown = [name for name in step.inputs if name not in declared]
    if unknown:
        raise WorkflowValidationError(
            f"{path}: step {step.id!r} passes unknown input(s): "
            f"{', '.join(sorted(unknown))} "
            f"(declared: {', '.join(sorted(declared)) or 'none'})"
        )
    for name, value in step.inputs.items():
        _check_value(
            path,
            f"step {step.id!r} input {name!r}",
            value,
            declared[name].type,
            definition,
            step_ids,
            map_element=step.as_name,
        )
    for name, spec in declared.items():
        if spec.required and name not in step.inputs:
            raise WorkflowValidationError(
                f"{path}: step {step.id!r} is missing required input {name!r}"
            )


def _validate_step_needs(
    definition: WorkflowDef, step_ids: dict[str, StepDef]
) -> None:
    for step in definition.steps:
        for need in step.needs:
            if need not in step_ids:
                raise WorkflowValidationError(
                    f"{definition.file}: step {step.id!r} needs unknown step {need!r}"
                )
            if need == step.id:
                raise WorkflowValidationError(
                    f"{definition.file}: step {step.id!r} cannot need itself"
                )


def _validate_gate_shape(definition: WorkflowDef, step: StepDef) -> None:
    path = definition.file
    if step.is_map:
        raise WorkflowValidationError(f"{path}: gate {step.id!r} cannot use 'map'")
    if "retry" in step.raw_fields:
        raise WorkflowValidationError(f"{path}: gate {step.id!r} cannot use 'retry'")
    if "on_error" in step.raw_fields:
        raise WorkflowValidationError(f"{path}: gate {step.id!r} cannot use 'on_error'")
    if step.timeout is not None:
        raise WorkflowValidationError(f"{path}: gate {step.id!r} cannot use 'timeout'")
    if "concurrency" in step.raw_fields:
        raise WorkflowValidationError(
            f"{path}: gate {step.id!r} cannot use 'concurrency'"
        )
    if "as" in step.raw_fields:
        raise WorkflowValidationError(f"{path}: gate {step.id!r} cannot use 'as'")
    seen: set[str] = set()
    for action in step.gate.actions:
        if action.id in seen:
            raise WorkflowValidationError(
                f"{path}: gate {step.id!r} has duplicate action id {action.id!r}"
            )
        seen.add(action.id)
    if not step.gate.title.strip() and not step.gate.instructions.strip():
        raise WorkflowValidationError(
            f"{path}: gate {step.id!r} needs a title or instructions"
        )


def _validate_gate(
    definition: WorkflowDef, step: StepDef, step_ids: dict[str, StepDef]
) -> None:
    path = definition.file
    gate = step.gate
    gate_inputs = set(step.inputs)
    for label, text in [
        ("title", gate.title),
        ("instructions", gate.instructions),
        *[(f"action {action.id}", f"{action.label} {action.description}") for action in gate.actions],
    ]:
        for expression in references.template_references(text):
            ref = references.checked_reference(
                expression, f"{path}: gate {step.id!r} {label}"
            )
            if ref.kind != "input" or ref.name not in gate_inputs:
                raise WorkflowValidationError(
                    f"{path}: gate {step.id!r} {label} may only reference its own "
                    f"inputs (got {{{{{expression}}}}})"
                )
    for name, value in step.inputs.items():
        _check_value(
            path,
            f"gate {step.id!r} input {name!r}",
            value,
            "json",
            definition,
            step_ids,
            map_element=None,
            force_interpolation=True,
        )


def _validate_when(definition: WorkflowDef, step_ids: dict[str, StepDef]) -> None:
    for step in definition.steps:
        if step.when is None:
            continue
        expression = references.single_expression(
            step.when, f"{definition.file}: step {step.id!r} 'when'"
        )
        map_element = step.as_name if step.is_map else None

        def is_known(path_name: str) -> bool:
            return (
                _reference_type(
                    definition, step_ids, path_name, map_element=map_element
                )
                is not None
            )

        try:
            expressions.validate(expression, is_known)
        except expressions.ExpressionError as exc:
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} when: {exc}"
            ) from exc
        if step.is_map and map_element in expressions.references(expression):
            raise WorkflowValidationError(
                f"{definition.file}: step {step.id!r} 'when' on a map step must not "
                f"reference the element {map_element!r}"
            )


def _check_value(
    path: Any,
    where: str,
    value: Any,
    declared_type: str,
    definition: WorkflowDef,
    step_ids: dict[str, StepDef],
    *,
    map_element: str | None,
    force_interpolation: bool = False,
) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _check_value(
                path, where, item, declared_type, definition, step_ids,
                map_element=map_element, force_interpolation=force_interpolation,
            )
        return
    if isinstance(value, list):
        for item in value:
            _check_value(
                path, where, item, declared_type, definition, step_ids,
                map_element=map_element, force_interpolation=force_interpolation,
            )
        return
    if not isinstance(value, str):
        try:
            coerce_input(value, declared_type)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise WorkflowValidationError(
                f"{path}: {where} must be a {declared_type} (got {value!r}): {exc}"
            ) from exc
        return

    parts = references.split_template(value)
    ref_parts = [part for kind, part in parts if kind == "ref"]
    if not ref_parts:
        try:
            coerce_input(value, declared_type)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise WorkflowValidationError(
                f"{path}: {where} must be a {declared_type} (got {value!r}): {exc}"
            ) from exc
        return

    if len(parts) == 1 and parts[0][0] == "ref":
        produced = _reference_type(
            definition, step_ids, parts[0][1], map_element=map_element
        )
        if produced is None:
            raise WorkflowValidationError(
                f"{path}: {where} references unknown {{{{{parts[0][1]}}}}}"
            )
        if not types_compatible(declared_type, produced):
            raise WorkflowValidationError(
                f"{path}: {where} expects {declared_type} but "
                f"{{{{{parts[0][1]}}}}} produces {produced}"
            )
        return

    if not force_interpolation and declared_type not in ("str", "path", "json"):
        raise WorkflowValidationError(
            f"{path}: {where} of type {declared_type} cannot be interpolated "
            "(only str/path/json allow text around a reference)"
        )
    for expression in ref_parts:
        if _reference_type(definition, step_ids, expression, map_element=map_element) is None:
            raise WorkflowValidationError(
                f"{path}: {where} references unknown {{{{{expression}}}}}"
            )


def _reference_type(
    definition: WorkflowDef,
    step_ids: dict[str, StepDef],
    expression: str,
    *,
    map_element: str | None = None,
) -> str | None:
    """Type produced by a reference, or ``None`` when unknown."""
    try:
        ref = references.parse_reference(expression)
    except references.ReferenceError:
        return None
    if ref.kind == "input":
        spec = definition.inputs.get(ref.name)
        return spec.type if spec else None
    if ref.kind == "name":
        if ref.name in WORKFLOW_RESERVED:
            return "path"
        if map_element and ref.name == map_element:
            for step in step_ids.values():
                if step.as_name == ref.name:
                    return step.element_type
        return None
    step = step_ids.get(ref.step_id)
    if step is None:
        return None
    table = step.reference_types()
    produced = table.get("output") if ref.single_output else table.get(f"outputs.{ref.output_name}")
    if produced is not None and step.is_map:
        # A map step resolves to the ordered list of its items' results.
        return f"list[{produced}]"
    return produced


def _validate_graph(
    definition: WorkflowDef, step_ids: dict[str, StepDef]
) -> None:
    edges: dict[str, set[str]] = {step.id: set(step.needs) for step in definition.steps}
    for step in definition.steps:
        for value in step.inputs.values():
            for expression in references.template_references(value):
                try:
                    ref = references.parse_reference(expression)
                except references.ReferenceError:
                    continue
                if ref.kind == "step":
                    edges[step.id].add(ref.step_id)
        if step.map_template:
            try:
                ref = references.parse_reference(
                    references.single_expression(step.map_template, "map")
                )
                if ref.kind == "step":
                    edges[step.id].add(ref.step_id)
            except references.ReferenceError:
                pass
        if step.when:
            try:
                expression = references.single_expression(step.when, "when")
            except references.ReferenceError:
                expression = ""
            for path_name in expressions.references(expression):
                if path_name.startswith("steps."):
                    edges[step.id].add(path_name.split(".")[1])

    state: dict[str, int] = {}

    def visit(node: str, trail: list[str]) -> None:
        if state.get(node) == 1:
            cycle = " -> ".join(trail[trail.index(node) :] + [node])
            raise WorkflowValidationError(
                f"{definition.file}: cycle in the step graph: {cycle}"
            )
        if state.get(node) == 2:
            return
        state[node] = 1
        for parent in sorted(edges.get(node, ())):
            visit(parent, trail + [node])
        state[node] = 2

    for step in definition.steps:
        visit(step.id, [])


def _validate_workflow_outputs(
    definition: WorkflowDef, step_ids: dict[str, StepDef]
) -> None:
    for name, binding in definition.outputs.items():
        if not _NAME_RE.match(name):
            raise WorkflowValidationError(
                f"{definition.file}: invalid workflow output name {name!r}"
            )
        if not is_known(binding.type) or binding.type == "none":
            raise WorkflowValidationError(
                f"{definition.file}: workflow output {name!r} has invalid type "
                f"{binding.type!r}"
            )
        expression = references.single_expression(
            binding.from_expr, f"{definition.file}: output {name!r} 'from'"
        )
        produced = _reference_type(definition, step_ids, expression)
        if produced is None:
            raise WorkflowValidationError(
                f"{definition.file}: workflow output {name!r} references unknown "
                f"{{{{{expression}}}}}"
            )
        if not types_compatible(binding.type, produced):
            raise WorkflowValidationError(
                f"{definition.file}: workflow output {name!r} is {binding.type} "
                f"but {{{{{expression}}}}} produces {produced}"
            )
