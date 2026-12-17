"""Type names, coercion and rendering for workflow definitions.

The type vocabulary is deliberately tiny (``08-task-format.md`` §5/§6):

``str``, ``path``, ``int``, ``bool``, ``list[path]``, ``list[str]``, ``json``
and ``none`` (output only).

Values are kept JSON-safe throughout (``path`` is a string, not
``pathlib.Path``) because every step result is stored in ``result_json`` and
resolved back through the task-call argument machinery.
"""
from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Iterable

SCALAR_TYPES = ("str", "path", "int", "bool", "json")
LIST_TYPES = ("list[path]", "list[str]")
ALL_TYPES = SCALAR_TYPES + LIST_TYPES + ("none",)
#: ``none`` only makes sense for the single ``output`` form.
OUTPUT_TYPES = SCALAR_TYPES + LIST_TYPES

#: How raw result text maps onto the declared outputs (``parser:``).
#: ``auto``/``json`` keep the historical behaviour (single output parsed by
#: its type, named outputs as a JSON object); ``lines`` and ``csv`` map
#: positional text onto named outputs without requiring JSON, and ``kv``
#: maps ``key: value`` lines by key name.
PARSER_FORMATS = ("auto", "json", "lines", "csv", "kv")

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


def _spec_parts(spec: Any) -> tuple[str, tuple[str, ...]]:
    """Normalise an output spec to ``(type, allowed values)``.

    Accepts the historical plain type string, a ``(type, values)`` tuple, or
    the ``{"type": ..., "values": [...]}`` payload the engine passes to the
    parse stage.
    """
    if spec is None:
        return "", ()
    if isinstance(spec, str):
        return spec, ()
    if isinstance(spec, dict):
        raw_values = spec.get("values") or ()
        return str(spec.get("type") or ""), tuple(str(value) for value in raw_values)
    if isinstance(spec, (list, tuple)) and spec:
        raw_values = spec[1] if len(spec) > 1 else ()
        return str(spec[0]), tuple(str(value) for value in (raw_values or ()))
    return str(spec), ()


def _check_values(value: Any, values: tuple[str, ...], where: str) -> Any:
    """Validate *value* against an declared ``values:`` enum.

    Matching is case-insensitive and the canonical declared spelling is
    returned, so ``Erledigt`` parses to the declared ``erledigt``.
    """
    if not values:
        return value
    if isinstance(value, list):
        return [_check_values(item, values, where) for item in value]
    text = value if isinstance(value, str) else str(value)
    for allowed in values:
        if text.casefold() == allowed.casefold():
            return allowed
    raise TypeMismatch(
        f"{where}: expected one of {', '.join(values)}, got {text!r}"
    )


def parse_single(text: str, type_name: str, values: tuple[str, ...] = ()) -> Any:
    """Parse raw stdout/LLM text into the single declared output type."""
    if type_name == "none":
        return None
    if type_name == "str":
        result: Any = strip_code_fence(text).strip()
    elif type_name == "path":
        result = strip_code_fence(text).strip()
    elif type_name == "json":
        result = parse_json(text)
    elif type_name == "int":
        result = coerce(strip_code_fence(text), "int")
    elif type_name == "bool":
        result = coerce(strip_code_fence(text), "bool")
    elif type_name in LIST_TYPES:
        # list[...] — a JSON array wins, otherwise one trimmed line per item.
        cleaned = strip_code_fence(text)
        if cleaned.startswith("["):
            result = coerce(parse_json(cleaned), type_name)
        else:
            result = coerce(_line_items(text), type_name)
    else:
        raise TypeMismatch(f"unknown type {type_name!r}")
    return _check_values(result, values, "output")


def parse_named(text: str, outputs: dict[str, Any]) -> dict[str, Any]:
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
    result: dict[str, Any] = {}
    for name, raw_spec in outputs.items():
        type_name, values = _spec_parts(raw_spec)
        result[name] = _check_values(coerce(data[name], type_name), values, name)
    return result


def _clean_line(line: str) -> str:
    return line.strip().strip("`").strip()


def parse_lines(text: str, outputs: dict[str, Any]) -> dict[str, Any]:
    """Map positional lines onto the named outputs, in declaration order.

    Every scalar output consumes exactly one line; a list output (only
    allowed last) consumes all remaining lines, possibly none. Blank lines
    and one surrounding code fence are normalised away first, and each
    line is trimmed of surrounding whitespace/backticks.
    """
    specs = [(name, _spec_parts(raw)) for name, raw in outputs.items()]
    if not specs:
        raise TypeMismatch("lines parser: no named outputs declared")
    for name, (type_name, _values) in specs[:-1]:
        if type_name in LIST_TYPES:
            raise TypeMismatch(
                f"lines parser: list output {name!r} must be the last output"
            )
    last_name, (last_type, _last_values) = specs[-1]
    last_is_list = last_type in LIST_TYPES
    scalar_count = len(specs) - 1 if last_is_list else len(specs)
    lines = [
        cleaned
        for cleaned in (_clean_line(line) for line in strip_code_fence(text).splitlines())
        if cleaned
    ]
    if len(lines) < scalar_count:
        expected = ", ".join(name for name, _spec in specs[:scalar_count])
        raise TypeMismatch(
            f"lines parser: expected at least {scalar_count} line(s) "
            f"({expected}), got {len(lines)}"
        )
    if not last_is_list and len(lines) != len(specs):
        expected = ", ".join(name for name, _spec in specs)
        raise TypeMismatch(
            f"lines parser: expected exactly {len(specs)} line(s) "
            f"({expected}), got {len(lines)}"
        )
    result: dict[str, Any] = {}
    for index, (name, (type_name, values)) in enumerate(specs[:scalar_count]):
        where = f"line {index + 1} ({name})"
        try:
            value = parse_single(lines[index], type_name)
        except TypeMismatch as exc:
            raise TypeMismatch(f"{where}: {exc}") from exc
        result[name] = _check_values(value, values, where)
    if last_is_list:
        element_type = item_type(last_type) or "str"
        items: list[Any] = []
        for offset, line in enumerate(lines[scalar_count:]):
            where = f"line {scalar_count + offset + 1} ({last_name})"
            try:
                item = parse_single(line, element_type)
            except TypeMismatch as exc:
                raise TypeMismatch(f"{where}: {exc}") from exc
            items.append(_check_values(item, _last_values, where))
        result[last_name] = items
    return result


def parse_csv(text: str, outputs: dict[str, Any]) -> dict[str, Any]:
    """Map one CSV row onto the named outputs, in declaration order.

    Quoting is honoured (a quoted field may contain commas or newlines);
    exactly one non-empty row with exactly one field per output is required.
    List outputs are not supported — use ``lines`` or ``json`` for those.
    """
    specs = [(name, _spec_parts(raw)) for name, raw in outputs.items()]
    if not specs:
        raise TypeMismatch("csv parser: no named outputs declared")
    for name, (type_name, _values) in specs:
        if type_name in LIST_TYPES:
            raise TypeMismatch(
                f"csv parser: list output {name!r} is not supported "
                "(use lines or json)"
            )
    cleaned = strip_code_fence(text)
    rows = [
        row
        for row in csv.reader(io.StringIO(cleaned))
        if any(cell.strip() for cell in row)
    ]
    if not rows:
        raise TypeMismatch("csv parser: expected one row, got none")
    if len(rows) > 1:
        raise TypeMismatch(
            f"csv parser: expected exactly one row, got {len(rows)}"
        )
    fields = [_clean_line(field) for field in rows[0]]
    if len(fields) != len(specs):
        expected = ", ".join(name for name, _spec in specs)
        raise TypeMismatch(
            f"csv parser: expected {len(specs)} field(s) ({expected}), "
            f"got {len(fields)}: {fields!r}"
        )
    result: dict[str, Any] = {}
    for index, (name, (type_name, values)) in enumerate(specs):
        where = f"field {index + 1} ({name})"
        try:
            value = parse_single(fields[index], type_name)
        except TypeMismatch as exc:
            raise TypeMismatch(f"{where}: {exc}") from exc
        result[name] = _check_values(value, values, where)
    return result


_KV_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\s*[:=]\s*(.*)$")


def _clean_kv_value(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("`", '"', "'"):
        text = text[1:-1].strip()
    return text


def parse_kv(text: str, outputs: dict[str, Any]) -> dict[str, Any]:
    """Map ``key: value`` lines onto the named outputs, matched by key name.

    `key: value` is canonical; `key=value` is accepted as well (the key is
    anchored, so a value may itself contain ``:`` or ``=``). Keys match
    case-insensitively and may appear in any order. Every declared key must
    appear exactly once — its value may be empty — and unknown keys, lines
    without a separator, or duplicates fail. List outputs are not supported
    (use ``lines`` or ``json`` for those).
    """
    specs = [(name, _spec_parts(raw)) for name, raw in outputs.items()]
    if not specs:
        raise TypeMismatch("kv parser: no named outputs declared")
    for name, (type_name, _values) in specs:
        if type_name in LIST_TYPES:
            raise TypeMismatch(
                f"kv parser: list output {name!r} is not supported "
                "(use lines or json)"
            )
    declared = {name.casefold(): name for name, _spec in specs}
    expected = ", ".join(name for name, _spec in specs)
    values_by_name: dict[str, str] = {}
    for offset, raw_line in enumerate(strip_code_fence(text).splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        match = _KV_LINE_RE.match(line)
        if match is None:
            raise TypeMismatch(
                f"kv parser line {offset + 1}: expected 'key: value', got {line!r}"
            )
        key_raw, value = match.groups()
        key = declared.get(key_raw.casefold())
        if key is None:
            raise TypeMismatch(
                f"kv parser line {offset + 1}: unknown key {key_raw!r} "
                f"(expected one of: {expected})"
            )
        if key in values_by_name:
            raise TypeMismatch(
                f"kv parser line {offset + 1}: duplicate key {key_raw!r}"
            )
        values_by_name[key] = _clean_kv_value(value)
    missing = [name for name, _spec in specs if name not in values_by_name]
    if missing:
        raise TypeMismatch(
            f"kv parser: missing key(s): {', '.join(missing)} "
            f"(expected one line per key: {expected})"
        )
    result: dict[str, Any] = {}
    for name, (type_name, values) in specs:
        where = f"key {name}"
        try:
            value = parse_single(values_by_name[name], type_name)
        except TypeMismatch as exc:
            raise TypeMismatch(f"{where}: {exc}") from exc
        result[name] = _check_values(value, values, where)
    return result


def _describe_spec(name: str, type_name: str, values: tuple[str, ...]) -> str:
    text = f"{name} ({type_name})"
    if values:
        text += f": one of {', '.join(values)}"
    return text


def describe_declared(
    parser: str = "auto",
    output: Any = None,
    outputs: dict[str, Any] | None = None,
) -> str:
    """Human-readable expected-format description of the declared outputs.

    Used in agent correction messages so the model learns the exact shape
    the parser expects, from the same spec that validates it.
    """
    fmt = (parser or "auto").strip().lower()
    specs = [(name, _spec_parts(raw)) for name, raw in (outputs or {}).items()]
    if fmt == "lines" and specs:
        lines: list[str] = []
        has_trailing_list = specs[-1][1][0] in LIST_TYPES
        scalars = specs[:-1] if has_trailing_list else specs
        for index, (name, (type_name, values)) in enumerate(scalars):
            lines.append(f"Line {index + 1}: {_describe_spec(name, type_name, values)}")
        if has_trailing_list:
            name, (type_name, _values) = specs[-1]
            lines.append(
                f"Lines {len(scalars) + 1}+: {name} ({type_name}): "
                "one item per line (zero or more lines)"
            )
        return "\n".join(lines)
    if fmt == "csv" and specs:
        fields = ", ".join(_describe_spec(name, t, v) for name, (t, v) in specs)
        return f"One CSV row with {len(specs)} field(s): {fields}"
    if fmt == "kv" and specs:
        lines = [
            "- " + _describe_spec(name, t, v) for name, (t, v) in specs
        ]
        return (
            "'key: value' lines ('key=value' also accepted), one per key, "
            "exactly these keys (values may be empty):\n" + "\n".join(lines)
        )
    if specs:
        keys = ", ".join(_describe_spec(name, t, v) for name, (t, v) in specs)
        return (
            "A single JSON object with exactly these keys (no other keys, "
            f"no extra prose): {keys}"
        )
    if output is not None:
        type_name, values = _spec_parts(output)
        text = f"A single {type_name} value"
        if type_name in LIST_TYPES:
            text += ": a JSON array or one item per line"
        if values:
            text += f": one of {', '.join(values)}"
        return text
    return "Any text (no declared output)"


def parse_declared(
    text: str,
    *,
    parser: str = "auto",
    output: Any = None,
    outputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse *text* into the declared outputs using *parser* format.

    ``auto`` and ``json`` keep the historical mapping (named outputs as a
    JSON object, a single output parsed by its type); ``lines`` and ``csv``
    map positional text onto the named outputs, ``kv`` maps ``key: value``
    lines by key name.
    """
    fmt = (parser or "auto").strip().lower()
    if fmt not in PARSER_FORMATS:
        raise TypeMismatch(
            f"unknown output parser {fmt!r} "
            f"(expected {', '.join(PARSER_FORMATS)})"
        )
    if fmt in ("lines", "csv", "kv"):
        if output is not None:
            raise TypeMismatch(
                f"parser {fmt!r} requires named 'outputs', not a single 'output'"
            )
        if not outputs:
            raise TypeMismatch(f"parser {fmt!r} requires named 'outputs'")
        if fmt == "lines":
            return parse_lines(text, outputs)
        if fmt == "csv":
            return parse_csv(text, outputs)
        return parse_kv(text, outputs)
    if outputs:
        return parse_named(text, outputs)
    if output is not None:
        type_name, values = _spec_parts(output)
        return {"result": parse_single(text, type_name, values)}
    return {}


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
