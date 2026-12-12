"""Jinja2 templating for ``prompt`` and ``agent`` task bodies.

The body is a Jinja2 template (``SandboxedEnvironment``, no loader).  Declared
inputs and the reserved names are exposed as plain variables, so ``{{ text }}``
keeps working while ``{% if %}`` / ``{% for %}`` add control flow.

Validation happens before dispatch: syntax errors, unknown variables and
``include``/``import`` are rejected while the definition is loaded.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Iterable

from jinja2 import StrictUndefined, TemplateSyntaxError, UndefinedError, meta, nodes
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment

from runtime.workflows.errors import WorkflowValidationError
from runtime.workflows.types import stringify

#: Input names that cannot be used in a Jinja body: ``true``/``false``/``none``
#: resolve to literals, ``loop`` is injected by ``{% for %}`` and
#: ``inputs``/``steps`` would shadow the workflow reference namespaces.
FORBIDDEN_INPUT_NAMES = frozenset({"true", "false", "none", "loop", "inputs", "steps"})

#: A body may not pull templates from disk.
_FORBIDDEN_NODES = (nodes.Include, nodes.Import, nodes.FromImport, nodes.Extends)

_ENV = SandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
    finalize=stringify,
    loader=None,
    trim_blocks=False,
    lstrip_blocks=False,
    keep_trailing_newline=True,
)


def _syntax_message(name: str, exc: TemplateSyntaxError) -> str:
    where = name or "body"
    return f"{where}: template syntax error at line {exc.lineno}: {exc.message}"


def _template(body: str, name: str):
    try:
        return _compile(body)
    except TemplateSyntaxError as exc:
        raise WorkflowValidationError(_syntax_message(name, exc)) from exc


@lru_cache(maxsize=256)
def _compile(body: str):
    return _ENV.from_string(body)


def render_body(body: str, values: dict[str, Any], *, name: str = "") -> str:
    """Render *body* with *values* as the template context."""
    template = _template(body, name)
    try:
        return template.render(values)
    except UndefinedError as exc:
        raise WorkflowValidationError(f"{name or 'body'}: {exc}") from exc
    except SecurityError as exc:
        raise WorkflowValidationError(
            f"{name or 'body'}: template is not allowed to do that: {exc}"
        ) from exc


def used_names(body: str) -> set[str] | None:
    """Template variables used by *body*, or ``None`` when it does not parse."""
    try:
        ast = _ENV.parse(body)
    except TemplateSyntaxError:
        return None
    return set(meta.find_undeclared_variables(ast))


def validate_body(body: str, allowed: Iterable[str], *, name: str = "") -> None:
    """Check syntax, variables and forbidden constructs of a task body."""
    try:
        ast = _ENV.parse(body)
    except TemplateSyntaxError as exc:
        raise WorkflowValidationError(_syntax_message(name, exc)) from exc

    if next(ast.find_all(_FORBIDDEN_NODES), None) is not None:
        raise WorkflowValidationError(
            f"{name or 'body'}: include/import/extend is not allowed in a task body"
        )

    declared = set(allowed)
    for variable in sorted(meta.find_undeclared_variables(ast)):
        if variable not in declared:
            raise WorkflowValidationError(
                f"{name or 'body'}: unknown body reference {{{{{variable}}}}} "
                f"(inputs: {', '.join(sorted(declared)) or 'none'})"
            )
