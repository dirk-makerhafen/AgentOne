"""Frontmatter/body parsing for ``task.md`` and ``workflow.md``."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import frontmatter
import yaml

from runtime.workflows.definitions import (
    UNSET,
    GateAction,
    GateDef,
    InputSpec,
    OutputBinding,
    OutputSpec,
    RetrySpec,
    StepDef,
    TaskDef,
    WorkflowDef,
)
from runtime.workflows.errors import DefinitionError, WorkflowValidationError

TASK_FILE = "task.md"
WORKFLOW_FILE = "workflow.md"


def load_definition(folder: Path | str) -> TaskDef | WorkflowDef:
    """Load the definition in *folder* (exactly one of task.md/workflow.md)."""
    folder = Path(folder)
    if not folder.is_dir():
        raise DefinitionError(f"definition folder not found: {folder}")
    task_file = folder / TASK_FILE
    workflow_file = folder / WORKFLOW_FILE
    has_task = task_file.is_file()
    has_workflow = workflow_file.is_file()
    if has_task and has_workflow:
        raise DefinitionError(
            f"{folder} contains both {TASK_FILE} and {WORKFLOW_FILE}; "
            "a definition folder holds exactly one"
        )
    if not has_task and not has_workflow:
        raise DefinitionError(
            f"{folder} contains neither {TASK_FILE} nor {WORKFLOW_FILE}"
        )
    definition_id = path_to_definition_id(folder)
    if has_task:
        return parse_task_file(task_file, definition_id)
    return parse_workflow_file(workflow_file, definition_id)


def path_to_definition_id(folder: Path) -> str:
    """Derive ``<domain>/<name>`` from a definition folder path.

    The preferred route is :func:`definition_id_for` (relative to the known
    ``workflows/`` root); this fallback takes everything after the last
    ``workflows`` segment, or the last two segments.
    """
    parts = [part for part in Path(folder).parts if part not in ("/", "")]
    if "workflows" in parts:
        index = len(parts) - 1 - parts[::-1].index("workflows")
        tail = parts[index + 1 :]
        if tail:
            return "/".join(tail)
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return Path(folder).name


def definition_id_for(folder: Path, workflows_root: Path | None) -> str:
    """Return the id of *folder* relative to the ``workflows/`` root."""
    folder = Path(folder).resolve()
    if workflows_root is not None:
        try:
            rel = folder.relative_to(Path(workflows_root).resolve())
            return rel.as_posix()
        except ValueError:
            pass
    return path_to_definition_id(folder)


def parse_task_file(path: Path, definition_id: str) -> TaskDef:
    """Parse a ``task.md`` file."""
    path = Path(path)
    post = _load_post(path)
    meta = _mapping(post.metadata, "frontmatter", path)
    body = (post.content or "").strip()
    task_type = str(meta.get("type") or "").strip().lower()
    if task_type not in ("prompt", "agent", "script"):
        raise WorkflowValidationError(
            f"{path}: 'type' must be prompt, agent or script (got {task_type!r})"
        )
    inputs = parse_inputs(meta.get("inputs"), path)
    output, outputs = parse_outputs(meta, path)
    task = TaskDef(
        id=definition_id,
        folder=path.parent,
        file=path,
        type=task_type,
        title=str(meta.get("title") or ""),
        description=str(meta.get("description") or ""),
        inputs=inputs,
        output=output,
        outputs=outputs,
        parser=str(meta.get("parser") or "auto").strip().lower(),
        corrections=_int_or(meta.get("corrections"), 0),
        body=body,
        timeout=_int_or(meta.get("timeout"), 0),
        cwd=str(meta.get("cwd") or "workspace"),
        shell=str(meta.get("shell") or "bash"),
        model=str(meta.get("model") or "default"),
        tools=_string_list(meta["tools"]) if "tools" in meta else None,
        max_steps=_int_or(meta.get("max_steps"), None),
        frontmatter=dict(meta),
    )
    if not task.body:
        raise WorkflowValidationError(f"{path}: the body (the {task_type}) is empty")
    return task


def parse_workflow_file(path: Path, definition_id: str) -> WorkflowDef:
    """Parse a ``workflow.md`` file."""
    path = Path(path)
    post = _load_post(path)
    meta = _mapping(post.metadata, "frontmatter", path)
    body = post.content or ""
    steps, defaults, default_on_error = parse_steps_block(body, path)
    inputs = parse_inputs(meta.get("inputs"), path)
    outputs = parse_workflow_outputs(meta.get("outputs"), path)
    return WorkflowDef(
        id=definition_id,
        folder=path.parent,
        file=path,
        title=str(meta.get("title") or ""),
        description=str(meta.get("description") or ""),
        inputs=inputs,
        outputs=outputs,
        steps=steps,
        defaults=defaults,
        default_on_error=default_on_error,
        body=body,
        frontmatter=dict(meta),
    )


# ---------------------------------------------------------------------------
# Frontmatter bits
# ---------------------------------------------------------------------------

def _load_post(path: Path) -> frontmatter.Post:
    try:
        return frontmatter.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise DefinitionError(f"{path}: cannot read frontmatter ({exc})") from exc


def _mapping(value: Any, what: str, path: Path) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WorkflowValidationError(f"{path}: {what} must be a mapping")
    return value


def parse_inputs(raw: Any, path: Path) -> dict[str, InputSpec]:
    """Parse the ``inputs`` map."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise WorkflowValidationError(f"{path}: 'inputs' must be a mapping")
    inputs: dict[str, InputSpec] = {}
    for name, spec in raw.items():
        name = str(name)
        if not isinstance(spec, dict):
            raise WorkflowValidationError(
                f"{path}: input {name!r} must be a mapping with 'type'"
            )
        type_name = str(spec.get("type") or "").strip()
        if not type_name:
            raise WorkflowValidationError(f"{path}: input {name!r} has no 'type'")
        has_default = "default" in spec
        required = spec.get("required", None)
        if required is not None:
            required = bool(required)
        if has_default:
            if required is True:
                raise WorkflowValidationError(
                    f"{path}: input {name!r} is required and has a default"
                )
            required = False
        elif required is None:
            required = True
        inputs[name] = InputSpec(
            name=name,
            type=type_name,
            description=str(spec.get("description") or ""),
            required=bool(required),
            default=spec["default"] if has_default else UNSET,
        )
    return inputs


def parse_outputs(meta: dict[str, Any], path: Path) -> tuple[OutputSpec | None, dict[str, OutputSpec]]:
    """Parse ``output`` / ``outputs`` (at most one of them)."""
    has_output = meta.get("output") is not None
    has_outputs = meta.get("outputs") is not None
    if has_output and has_outputs:
        raise WorkflowValidationError(
            f"{path}: 'output' and 'outputs' are mutually exclusive"
        )
    if has_output:
        raw = meta.get("output")
        if not isinstance(raw, dict):
            raise WorkflowValidationError(f"{path}: 'output' must be a mapping")
        return (
            OutputSpec(
                type=str(raw.get("type") or ""),
                description=str(raw.get("description") or ""),
                values=_output_values(raw, path, "output"),
            ),
            {},
        )
    if has_outputs:
        raw = meta.get("outputs")
        if not isinstance(raw, dict) or not raw:
            raise WorkflowValidationError(
                f"{path}: 'outputs' must be a non-empty mapping"
            )
        specs: dict[str, OutputSpec] = {}
        for name, spec in raw.items():
            if not isinstance(spec, dict):
                raise WorkflowValidationError(
                    f"{path}: output {name!r} must be a mapping with 'type'"
                )
            specs[str(name)] = OutputSpec(
                type=str(spec.get("type") or ""),
                description=str(spec.get("description") or ""),
                values=_output_values(spec, path, str(name)),
            )
        return None, specs
    return None, {}


def _output_values(spec: dict[str, Any], path: Path, name: str) -> tuple[str, ...]:
    """Parse the optional ``values:`` enum of one output declaration."""
    raw = spec.get("values")
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise WorkflowValidationError(
            f"{path}: output {name!r} 'values' must be a list"
        )
    return tuple(str(value).strip() for value in raw)


def parse_workflow_outputs(raw: Any, path: Path) -> dict[str, OutputBinding]:
    """Parse the workflow ``outputs`` map (every entry needs ``from``)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise WorkflowValidationError(
            f"{path}: 'outputs' must be a non-empty mapping"
        )
    bindings: dict[str, OutputBinding] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            raise WorkflowValidationError(
                f"{path}: output {name!r} must be a mapping with 'type' and 'from'"
            )
        from_value = spec.get("from")
        if not isinstance(from_value, str) or not from_value.strip():
            raise WorkflowValidationError(
                f"{path}: workflow output {name!r} needs 'from'"
            )
        bindings[str(name)] = OutputBinding(
            type=str(spec.get("type") or ""),
            description=str(spec.get("description") or ""),
            from_expr=from_value.strip(),
        )
    return bindings


# ---------------------------------------------------------------------------
# The steps block
# ---------------------------------------------------------------------------

def _fenced_blocks(body: str) -> list[str]:
    """Yield the content of every ``` ... ``` fenced block in *body*."""
    blocks: list[str] = []
    current: list[str] | None = None
    for line in body.splitlines():
        stripped = line.strip()
        if current is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                current = []
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            blocks.append("\n".join(current))
            current = None
            continue
        current.append(line)
    return blocks


def parse_steps_block(body: str, path: Path) -> tuple[list[StepDef], RetrySpec, str]:
    """Find the single YAML block that declares ``steps``."""
    candidates: list[dict[str, Any]] = []
    for block in _fenced_blocks(body):
        try:
            data = yaml.safe_load(block)
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and "steps" in data:
            candidates.append(data)
    if not candidates:
        raise WorkflowValidationError(
            f"{path}: no fenced YAML block with 'steps' found"
        )
    if len(candidates) > 1:
        raise WorkflowValidationError(
            f"{path}: several fenced YAML blocks declare 'steps'; "
            "a workflow has exactly one steps block"
        )
    data = candidates[0]
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WorkflowValidationError(f"{path}: 'steps' must be a non-empty list")

    defaults_raw = data.get("defaults") or {}
    if not isinstance(defaults_raw, dict):
        raise WorkflowValidationError(f"{path}: 'defaults' must be a mapping")
    unknown_defaults = set(defaults_raw) - {"retry", "on_error"}
    if unknown_defaults:
        raise WorkflowValidationError(
            f"{path}: 'defaults' only supports retry and on_error "
            f"(got {', '.join(sorted(unknown_defaults))})"
        )
    defaults, default_on_error = _retry_and_on_error(defaults_raw, path, "defaults")

    steps = [_parse_step(raw, path, index) for index, raw in enumerate(raw_steps)]
    _apply_defaults(steps, defaults, default_on_error)
    return steps, defaults, default_on_error


def _apply_defaults(steps: list[StepDef], defaults: RetrySpec, default_on_error: str) -> None:
    """Merge workflow ``defaults`` into steps that do not set their own.

    A step-level ``retry`` replaces the whole default retry block.  Gates are
    exempt: they are never retried and cannot use ``on_error``.
    """
    for step in steps:
        if step.kind == "gate":
            continue
        if "retry" not in step.raw_fields:
            step.retry = defaults
        if "on_error" not in step.raw_fields:
            step.on_error = default_on_error


def _retry_and_on_error(raw: dict[str, Any], path: Path, where: str) -> tuple[RetrySpec, str]:
    retry = RetrySpec()
    if "retry" in raw:
        retry_raw = raw.get("retry") or {}
        if not isinstance(retry_raw, dict):
            raise WorkflowValidationError(f"{path}: {where}.retry must be a mapping")
        unknown = set(retry_raw) - {"attempts", "delay"}
        if unknown:
            raise WorkflowValidationError(
                f"{path}: {where}.retry only supports attempts and delay"
            )
        attempts = _int_or(retry_raw.get("attempts"), 1)
        delay = _int_or(retry_raw.get("delay"), 0)
        retry = RetrySpec(attempts=attempts, delay=delay)
    on_error = str(raw.get("on_error") or "fail").strip()
    return retry, on_error


def _parse_step(raw: Any, path: Path, index: int) -> StepDef:
    if not isinstance(raw, dict):
        raise WorkflowValidationError(f"{path}: step {index + 1} must be a mapping")
    step_id = str(raw.get("id") or "").strip()
    if not step_id:
        raise WorkflowValidationError(f"{path}: step {index + 1} has no 'id'")

    kinds = [key for key in ("task", "workflow", "gate") if key in raw]
    if len(kinds) != 1:
        raise WorkflowValidationError(
            f"{path}: step {step_id!r} must set exactly one of task, workflow, gate"
        )
    kind = kinds[0]

    unknown = set(raw) - {
        "id", "task", "workflow", "gate", "inputs", "map", "as",
        "concurrency", "needs", "when", "retry", "on_error", "timeout",
    }
    if unknown:
        raise WorkflowValidationError(
            f"{path}: step {step_id!r} has unknown field(s): "
            f"{', '.join(sorted(unknown))}"
        )

    gate = None
    target = None
    if kind == "gate":
        gate = _parse_gate(raw.get("gate"), step_id, path)
    else:
        target = str(raw.get(kind) or "").strip()
        if not target:
            raise WorkflowValidationError(
                f"{path}: step {step_id!r} has an empty {kind} id"
            )

    inputs = raw.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise WorkflowValidationError(f"{path}: step {step_id!r} 'inputs' must be a mapping")

    map_value = raw.get("map")
    if map_value is not None and not isinstance(map_value, str):
        raise WorkflowValidationError(
            f"{path}: step {step_id!r} 'map' must be a '{{{{ }}}}' string"
        )

    needs = raw.get("needs") or []
    if not isinstance(needs, list) or any(not isinstance(item, str) for item in needs):
        raise WorkflowValidationError(
            f"{path}: step {step_id!r} 'needs' must be a list of step ids"
        )

    when = raw.get("when")
    if when is not None and not isinstance(when, str):
        raise WorkflowValidationError(f"{path}: step {step_id!r} 'when' must be a string")

    retry, on_error = _retry_and_on_error(raw, path, f"step {step_id!r}")

    concurrency = _int_or(raw.get("concurrency"), 1)
    timeout = _int_or(raw.get("timeout"), None) if "timeout" in raw else None

    return StepDef(
        id=step_id,
        kind=kind,
        target=target,
        gate=gate,
        inputs=dict(inputs),
        map_template=map_value,
        as_name=str(raw.get("as") or "").strip() or None,
        concurrency=concurrency,
        needs=[str(item) for item in needs],
        when=when,
        retry=retry,
        on_error=on_error,
        timeout=timeout,
        raw_fields=frozenset(raw),
    )


def _parse_gate(raw: Any, step_id: str, path: Path) -> GateDef:
    if not isinstance(raw, dict):
        raise WorkflowValidationError(
            f"{path}: step {step_id!r} 'gate' must be a mapping"
        )
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list) or not actions_raw:
        raise WorkflowValidationError(
            f"{path}: gate {step_id!r} needs at least one action"
        )
    actions: list[GateAction] = []
    for action in actions_raw:
        if not isinstance(action, dict):
            raise WorkflowValidationError(
                f"{path}: gate {step_id!r} action must be a mapping"
            )
        action_id = str(action.get("id") or "").strip()
        label = str(action.get("label") or "").strip()
        if not action_id or not label:
            raise WorkflowValidationError(
                f"{path}: gate {step_id!r} actions need 'id' and 'label'"
            )
        actions.append(
            GateAction(
                id=action_id,
                label=label,
                description=str(action.get("description") or ""),
            )
        )
    return GateDef(
        title=str(raw.get("title") or ""),
        instructions=str(raw.get("instructions") or ""),
        actions=tuple(actions),
        allow_free_text=bool(raw.get("allow_free_text", False)),
    )


def _int_or(value: Any, default: int | None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise WorkflowValidationError(f"expected an integer, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowValidationError(f"expected an integer, got {value!r}") from exc


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(item) for item in value]
