"""Type names, coercion and rendering for workflow definitions.

The type vocabulary is deliberately tiny (``08-task-format.md`` §5/§6):

``str``, ``path``, ``int``, ``bool``, ``list[path]``, ``list[str]``, ``json``
and ``none`` (output only).

Values are kept JSON-safe throughout (``path`` is a string, not
``pathlib.Path``) because every step result is stored in ``result_json`` and
resolved back through the task-call argument machinery.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

SCALAR_TYPES = ("str", "path", "int", "bool", "json")
LIST_TYPES = ("list[path]", "list[str]")
ALL_TYPES = SCALAR_TYPES + LIST_TYPES + ("none",)
#: ``none`` only makes sense for the single ``output`` form.
OUTPUT_TYPES = SCALAR_TYPES + LIST_TYPES

_LIST_ITEM_TYPES = {"list[path]": "path", "list[str]": "str"}


class TypeMismatch(ValueError):
    """A value does not match its declared workflow type."""


def is_known(type_name: Any) -> bool:
    """Whether *type_name* is one of the supported workflow types."""
    return isinstance(type_name, str) and type_name in ALL_TYPES


def item_type(type_name: str) -> str | None:
    """Return the element type of a list type, or ``None``."""
    return _LIST_ITEM_TYPES.get(type_name)


# ---------------------------------------------------------------------------
# Raw text normalisation
# ---------------------------------------------------------------------------

def strip_code_fence(text: str) -> str:
    """Remove one surrounding Markdown code fence and surrounding blank lines.

    That is normalisation, not repair: broken JSON or extra prose around a
    fenced value still fails to parse downstream.
    """
    value = (text or "").strip("\n\r")
    lines = value.splitlines()
    if len(lines) >= 2 and lines[0].strip().startswith("```"):
        first = lines[0].strip()
        # A fence may carry a language tag (```json), anything else on the
        # opening line means it is prose, not a fence.
        info = first[3:].strip()
        if not info or info.isalnum() or info.replace("_", "").isalnum():
            if lines[-1].strip().startswith("```"):
                value = "\n".join(lines[1:-1])
    return value.strip("\n\r")


def parse_json(text: str) -> Any:
    """Parse JSON, tolerating one surrounding code fence."""
    cleaned = strip_code_fence(text)
    try:
        return json.loads(cleaned)
    except (TypeError, ValueError) as exc:
        raise TypeMismatch(f"invalid JSON: {exc}") from exc


def _line_items(text: str) -> list[str]:
    return [line.strip() for line in strip_code_fence(text).splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Coercion
# ---------------------------------------------------------------------------

def _as_text(value: Any, type_name: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    raise TypeMismatch(f"expected {type_name}, got {type_name_of(value)}")


def type_name_of(value: Any) -> str:
    """Human-readable type name for error messages."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, dict):
        return "json"
    return type(value).__name__


def coerce(value: Any, type_name: str) -> Any:
    """Coerce an already-typed value (JSON-decoded) to *type_name*.

    Used for named outputs, where the value arrives as parsed JSON, and for
    workflow output collection.
    """
    if not is_known(type_name):
        raise TypeMismatch(f"unknown type {type_name!r}")
    if type_name == "none":
        return None
    if type_name in ("str", "path"):
        return _as_text(value, type_name)
    if type_name == "int":
        if isinstance(value, bool):
            raise TypeMismatch("expected int, got bool")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            return int(value.strip())
        raise TypeMismatch(f"expected int, got {type_name_of(value)}")
    if type_name == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        raise TypeMismatch(f"expected bool, got {type_name_of(value)}")
    if type_name == "json":
        return value
    element = _LIST_ITEM_TYPES[type_name]
    if isinstance(value, (str, bytes)):
        raise TypeMismatch(f"expected {type_name}, got str")
    if not isinstance(value, (list, tuple)):
        raise TypeMismatch(f"expected {type_name}, got {type_name_of(value)}")
    return [coerce(item, element) for item in value]


def parse_single(text: str, type_name: str) -> Any:
    """Parse raw stdout/LLM text into the single declared output type."""
    if type_name == "none":
        return None
    if type_name == "str":
        return strip_code_fence(text).strip()
    if type_name == "path":
        return strip_code_fence(text).strip()
    if type_name == "json":
        return parse_json(text)
    if type_name == "int":
        return coerce(strip_code_fence(text), "int")
    if type_name == "bool":
        return coerce(strip_code_fence(text), "bool")
    # list[...] — a JSON array wins, otherwise one trimmed line per item.
    cleaned = strip_code_fence(text)
    if cleaned.startswith("["):
        return coerce(parse_json(cleaned), type_name)
    return coerce(_line_items(text), type_name)


def parse_named(text: str, outputs: dict[str, str]) -> dict[str, Any]:
    """Parse raw text into the declared named outputs.

    The text must be a JSON object with exactly the declared keys; ``json``
    always wins (no line-list fallback for named outputs).
    """
    data = parse_json(text)
    if not isinstance(data, dict):
        raise TypeMismatch(f"expected a JSON object, got {type_name_of(data)}")
    missing = [name for name in outputs if name not in data]
    extra = [name for name in data if name not in outputs]
    if missing:
        raise TypeMismatch(f"missing output key(s): {', '.join(sorted(missing))}")
    if extra:
        raise TypeMismatch(f"unexpected output key(s): {', '.join(sorted(extra))}")
    return {name: coerce(data[name], type_name) for name, type_name in outputs.items()}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def accepts(value: Any, type_name: str) -> bool:
    """Whether *value* can be used for an input of *type_name*.

    Loose on purpose: a ``path`` input accepts a ``str``, an ``int`` input
    accepts an integral ``str`` (CLI/cron callers pass text).
    """
    try:
        coerce(value, type_name)
        return True
    except (TypeMismatch, TypeError):
        return False


def coerce_input(value: Any, type_name: str) -> Any:
    """Coerce a call-site input value, raising :class:`TypeMismatch`."""
    return coerce(value, type_name)


# ---------------------------------------------------------------------------
# Script environment rendering
# ---------------------------------------------------------------------------

def render_env_value(value: Any, type_name: str = "json") -> str:
    """Render a value for a ``TASK_INPUT_*`` environment variable.

    ``bool`` → ``true``/``false``; lists → one item per line; ``json`` →
    JSON text; scalars unchanged.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "\n".join(render_env_value(item, item_type(type_name) or "str") for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def stringify(value: Any) -> str:
    """Render a reference value for interpolation inside prose."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return json.dumps([_jsonable(item) for item in value], ensure_ascii=False)
    if isinstance(value, dict):
        return json.dumps(_jsonable(value), ensure_ascii=False)
    return str(value)


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)


def join_names(names: Iterable[str]) -> str:
    """``", "``-join helper used in error messages."""
    return ", ".join(names)
