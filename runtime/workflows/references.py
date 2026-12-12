"""``{{ }}`` reference parsing, typing and interpolation.

Rules (``docs/workflows/task-format.md``, ``docs/workflows/workflow-format.md``):

* a value that is **exactly one** reference keeps the referenced type,
* a reference inside larger text is interpolated as text,
* a literal ``{{`` is written ``\\{{``.

Task bodies are Jinja2 templates instead (``templating.py``); this module
renders workflow values and gate texts.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

from runtime.workflows.errors import WorkflowValidationError
from runtime.workflows.types import stringify

RESERVED_TASK_NAMES = ("workspace_root", "task_dir", "task_id")
RESERVED_WORKFLOW_NAMES = ("workspace_root", "workflow_dir", "workflow_id")
RESERVED_NAMES = ("workspace_root", "task_dir", "task_id", "workflow_dir", "workflow_id")

_STEP_REF_RE = re.compile(
    r"^steps\.(?P<step>[a-z][a-z0-9_]*)\.(?P<rest>output|outputs\.(?P<name>[a-z][a-z0-9_]*))$"
)
_INPUT_REF_RE = re.compile(r"^inputs\.(?P<name>[a-z][a-z0-9_]*)$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ReferenceError(WorkflowValidationError):
    """A ``{{ }}`` reference is malformed or points at something unknown."""


@dataclass(frozen=True)
class Reference:
    """A parsed reference expression."""

    raw: str
    kind: str  # "input" | "step" | "name"
    name: str = ""
    step_id: str = ""
    output_name: str | None = None
    single_output: bool = False

    @property
    def is_step(self) -> bool:
        return self.kind == "step"


def parse_reference(expression: str) -> Reference:
    """Parse the inside of a ``{{ ... }}`` reference."""
    expr = (expression or "").strip()
    if not expr:
        raise ReferenceError("empty reference")
    step = _STEP_REF_RE.match(expr)
    if step:
        rest = step.group("rest")
        output_name = step.group("name")
        return Reference(
            raw=expr,
            kind="step",
            step_id=step.group("step"),
            output_name=output_name,
            single_output=rest == "output",
        )
    input_match = _INPUT_REF_RE.match(expr)
    if input_match:
        return Reference(raw=expr, kind="input", name=input_match.group("name"))
    if _NAME_RE.match(expr):
        return Reference(raw=expr, kind="name", name=expr)
    raise ReferenceError(
        f"unsupported reference {{{{{expr}}}}}; use inputs.<name>, "
        "steps.<id>.output or steps.<id>.outputs.<name>"
    )


# ---------------------------------------------------------------------------
# Template splitting / rendering
# ---------------------------------------------------------------------------

def split_template(text: str) -> list[tuple[str, str]]:
    """Split *text* into ``("text", s)`` / ``("ref", expr)`` parts."""
    parts: list[tuple[str, str]] = []
    buffer: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        if text.startswith(r"\{{", index):
            buffer.append("{{")
            index += 3
            continue
        if text.startswith("{{", index):
            end = text.find("}}", index + 2)
            if end < 0:
                raise ReferenceError("unterminated {{ ... }} reference")
            if buffer:
                parts.append(("text", "".join(buffer)))
                buffer = []
            parts.append(("ref", text[index + 2 : end].strip()))
            index = end + 2
            continue
        buffer.append(text[index])
        index += 1
    if buffer:
        parts.append(("text", "".join(buffer)))
    return parts


def render(value: Any, lookup: Callable[[str], Any]) -> Any:
    """Render *value*, preserving types for single-reference values.

    Lists and dicts are rendered recursively so a reference can sit inside an
    otherwise literal structure.
    """
    if isinstance(value, list):
        return [render(item, lookup) for item in value]
    if isinstance(value, tuple):
        return tuple(render(item, lookup) for item in value)
    if isinstance(value, dict):
        return {key: render(item, lookup) for key, item in value.items()}
    if not isinstance(value, str):
        return value
    parts = split_template(value)
    refs = [part for kind, part in parts if kind == "ref"]
    if not refs:
        return "".join(part for kind, part in parts if kind == "text")
    if len(parts) == 1 and parts[0][0] == "ref":
        return lookup(parts[0][1])
    rendered: list[str] = []
    for kind, part in parts:
        rendered.append(part if kind == "text" else stringify(lookup(part)))
    return "".join(rendered)


def template_references(value: Any) -> list[str]:
    """Every reference expression contained in *value* (recursive)."""
    found: list[str] = []
    if isinstance(value, (list, tuple)):
        for item in value:
            found.extend(template_references(item))
        return found
    if isinstance(value, dict):
        for item in value.values():
            found.extend(template_references(item))
        return found
    if isinstance(value, str):
        for kind, part in split_template(value):
            if kind == "ref":
                found.append(part)
    return found


def single_expression(value: str, context: str = "value") -> str:
    """Return the expression inside a value that is exactly one ``{{ }}``.

    Used for ``when`` (which holds an expression, not a reference) and for
    ``map`` (which must hold exactly one list reference).
    """
    if not isinstance(value, str):
        raise ReferenceError(f"{context} must be a {{{{ }}}} expression")
    parts = split_template(value)
    if len(parts) == 1 and parts[0][0] == "ref":
        return parts[0][1]
    raise ReferenceError(f"{context} must be exactly one {{{{ }}}} expression")


def is_single_reference(value: Any) -> bool:
    """Whether *value* is a string consisting only of one reference."""
    if not isinstance(value, str):
        return False
    try:
        parts = split_template(value)
    except ReferenceError:
        return False
    return len(parts) == 1 and parts[0][0] == "ref"


def checked_reference(expression: str, context: str) -> Reference:
    """Parse a reference and surface a contextual error."""
    try:
        return parse_reference(expression)
    except ReferenceError as exc:
        raise ReferenceError(f"{context}: {exc}") from exc
