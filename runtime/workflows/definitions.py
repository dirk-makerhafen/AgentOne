"""Parsed definition objects for ``task.md`` and ``workflow.md``.

These are plain data containers: they carry the *declared* shape, never a
resolved value and never a DB row.  Registration/pinning lives in
``runtime.workflows.registration``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Union

#: Sentinel for "no ``default`` declared" — distinct from ``default: null``.
UNSET: Any = object()

DEFINITION_RETURN_CONTRACT = "answer_only"


@dataclass(frozen=True)
class InputSpec:
    """One declared input."""

    name: str
    type: str
    description: str = ""
    required: bool = True
    default: Any = UNSET

    @property
    def is_optional(self) -> bool:
        return not self.required


@dataclass(frozen=True)
class OutputSpec:
    """One declared output."""

    type: str
    description: str = ""
    #: Allowed values (``values:``) for str/path outputs; empty = any value.
    values: tuple[str, ...] = ()

    def payload(self) -> dict[str, Any]:
        """JSON-safe spec handed to the ``workflow_parse`` stage."""
        return {"type": self.type, "values": list(self.values)}


@dataclass(frozen=True)
class OutputBinding:
    """A workflow output plus the reference that produces it."""

    type: str
    description: str = ""
    from_expr: str = ""


@dataclass(frozen=True)
class RetrySpec:
    """Retry policy of a step (``attempts`` includes the first try)."""

    attempts: int = 1
    delay: int = 0

    @property
    def max_retries(self) -> int:
        """Framework retry count (retries *after* the first attempt)."""
        return max(0, self.attempts - 1)


@dataclass(frozen=True)
class GateAction:
    """One button of a human gate."""

    id: str
    label: str
    description: str = ""


@dataclass(frozen=True)
class GateDef:
    """A human decision point."""

    title: str = ""
    instructions: str = ""
    actions: tuple[GateAction, ...] = ()
    allow_free_text: bool = False

    @property
    def output_types(self) -> dict[str, str]:
        return {"decision": "str", "comment": "str"}


@dataclass
class TaskDef:
    """A parsed ``task.md``."""

    id: str
    folder: Path
    file: Path
    type: str  # prompt | agent | script
    title: str = ""
    description: str = ""
    inputs: dict[str, InputSpec] = field(default_factory=dict)
    output: OutputSpec | None = None
    outputs: dict[str, OutputSpec] = field(default_factory=dict)
    #: How the raw result text maps onto the outputs (``parser:``):
    #: ``auto`` (default), ``json``, ``lines``, ``csv`` or ``kv``.
    parser: str = "auto"
    #: Agent-only correction attempts after an unparsable result, each sent
    #: to the same child session (``corrections:`` frontmatter).
    corrections: int = 0
    body: str = ""
    #: Seconds; 0 = no timeout (the default for every task type).
    timeout: int = 0
    cwd: str = "workspace"
    shell: str = "bash"
    model: str = "default"
    tools: list[str] | None = None
    max_steps: int | None = None
    frontmatter: dict[str, Any] = field(default_factory=dict)
    kind: str = "task"

    @property
    def def_file_name(self) -> str:
        return self.file.name

    @property
    def single_output(self) -> bool:
        return self.output is not None

    @property
    def output_types(self) -> dict[str, str]:
        """Named output types (empty for the single-output form)."""
        return {name: spec.type for name, spec in self.outputs.items()}

    @property
    def has_exactly_one_output(self) -> bool:
        return self.single_output or len(self.outputs) == 1

    @property
    def output_type(self) -> str | None:
        """Type of ``steps.x.output`` — only when exactly one output exists."""
        if self.single_output:
            return self.output.type
        if len(self.outputs) == 1:
            return next(iter(self.outputs.values())).type
        return None

    def reference_types(self) -> dict[str, str]:
        """Every output referenceable as ``output`` / ``outputs.<name>``."""
        types: dict[str, str] = {}
        if self.single_output:
            types["output"] = self.output.type
        else:
            for name, spec in self.outputs.items():
                types[f"outputs.{name}"] = spec.type
        return types


@dataclass
class StepDef:
    """One entry of the ``steps`` list."""

    id: str
    kind: str  # "task" | "workflow" | "gate"
    target: str | None = None
    gate: GateDef | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    map_template: str | None = None
    as_name: str | None = None
    concurrency: int = 1
    needs: list[str] = field(default_factory=list)
    when: str | None = None
    retry: RetrySpec = field(default_factory=RetrySpec)
    on_error: str = "fail"
    timeout: int | None = None
    #: Fields actually present in the YAML entry (for gate restrictions).
    raw_fields: frozenset[str] = frozenset()
    # Filled by validation:
    target_kind: str = ""  # "task" | "workflow"
    output_types: dict[str, str] = field(default_factory=dict)
    single_output: bool = False
    output_type: str | None = None
    element_type: str | None = None

    @property
    def is_map(self) -> bool:
        return self.map_template is not None

    def reference_types(self) -> dict[str, str]:
        types: dict[str, str] = {}
        if self.kind == "gate":
            types["outputs.decision"] = "str"
            types["outputs.comment"] = "str"
            return types
        if self.single_output and self.output_type:
            types["output"] = self.output_type
        for name, type_name in self.output_types.items():
            types[f"outputs.{name}"] = type_name
        return types


@dataclass
class WorkflowDef:
    """A parsed ``workflow.md``."""

    id: str
    folder: Path
    file: Path
    title: str = ""
    description: str = ""
    inputs: dict[str, InputSpec] = field(default_factory=dict)
    outputs: dict[str, OutputBinding] = field(default_factory=dict)
    steps: list[StepDef] = field(default_factory=list)
    defaults: RetrySpec = field(default_factory=RetrySpec)
    default_on_error: str = "fail"
    body: str = ""
    frontmatter: dict[str, Any] = field(default_factory=dict)
    kind: str = "workflow"

    @property
    def def_file_name(self) -> str:
        return self.file.name

    @property
    def single_output(self) -> bool:
        return len(self.outputs) == 1

    @property
    def output_types(self) -> dict[str, str]:
        return {name: binding.type for name, binding in self.outputs.items()}

    @property
    def has_exactly_one_output(self) -> bool:
        return len(self.outputs) == 1

    @property
    def output_type(self) -> str | None:
        if len(self.outputs) == 1:
            return next(iter(self.outputs.values())).type
        return None

    def reference_types(self) -> dict[str, str]:
        types: dict[str, str] = {}
        if len(self.outputs) == 1:
            types["output"] = self.output_type or "json"
        for name, binding in self.outputs.items():
            types[f"outputs.{name}"] = binding.type
        return types

    def step_by_id(self, step_id: str) -> StepDef | None:
        for step in self.steps:
            if step.id == step_id:
                return step
        return None


#: A parsed definition of either kind.
Definition = Union[TaskDef, WorkflowDef]
