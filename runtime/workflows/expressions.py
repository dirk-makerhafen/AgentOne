"""Restricted expression evaluator for ``when``.

Only what ``09-workflow-format.md`` §4 allows:

* references (``steps.x.output``, ``steps.x.outputs.name``, ``inputs.y``,
  a ``map`` element name, or a reserved name),
* ``==``, ``!=``, ``<``, ``<=``, ``>``, ``>=``,
* ``and``, ``or``, ``not`` and parentheses,
* literals: strings, numbers, ``true``, ``false``, ``null``.

Logical operators follow Python: ``and``/``or`` short-circuit and return one
of their operands, and ``when`` is decided by Python truthiness (an empty
string, zero, ``null``, an empty list/dict are false; everything else is
true).

Arithmetic, function calls, indexing and assignment are rejected by the
tokenizer, so there is no ``eval`` and no code execution.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterator

from runtime.workflows.errors import WorkflowValidationError

_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<number>-?\d+(?:\.\d+)?)
      | (?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
      | (?P<op><=|>=|==|!=|<|>|\(|\))
      | (?P<name>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)
    )
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "true", "false", "null", "True", "False", "None"}
_COMPARATORS = {"==", "!=", "<", "<=", ">", ">="}


class ExpressionError(WorkflowValidationError):
    """The ``when`` expression is malformed or uses a forbidden construct."""


def _tokenize(expression: str) -> Iterator[tuple[str, Any]]:
    position = 0
    length = len(expression)
    while position < length:
        match = _TOKEN_RE.match(expression, position)
        if match is None:
            rest = expression[position:].strip()
            if not rest:
                break
            raise ExpressionError(
                f"unsupported token near {rest[:20]!r} (only comparisons, "
                "and/or/not, parentheses and literals are allowed)"
            )
        position = match.end()
        if match.group("number") is not None:
            raw = match.group("number")
            yield ("number", float(raw) if "." in raw else int(raw))
        elif match.group("string") is not None:
            yield ("string", _unquote(match.group("string")))
        elif match.group("op") is not None:
            yield ("op", match.group("op"))
        else:
            yield ("name", match.group("name"))


def _unquote(raw: str) -> str:
    body = raw[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), body)


class _Parser:
    """Parse an expression into a small tuple AST.

    Nodes are ``("literal", value)``, ``("name", path)``, ``("not", node)``,
    ``("and", [nodes])``, ``("or", [nodes])`` and
    ``("compare", left, [(operator, right), ...])``.  Keeping the AST separate
    lets evaluation short-circuit like Python and preserves operand results
    for ``and``/``or``.
    """

    def __init__(self, tokens: list[tuple[str, Any]]) -> None:
        self.tokens = tokens
        self.index = 0

    def peek(self) -> tuple[str, Any] | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def take(self) -> tuple[str, Any]:
        token = self.peek()
        if token is None:
            raise ExpressionError("unexpected end of expression")
        self.index += 1
        return token

    def at_keyword(self, *words: str) -> bool:
        token = self.peek()
        return bool(token and token[0] == "name" and token[1] in words)

    def parse(self) -> tuple[Any, ...]:
        node = self.parse_or()
        if self.peek() is not None:
            raise ExpressionError(f"unexpected trailing token {self.peek()[1]!r}")
        return node

    def parse_or(self) -> tuple[Any, ...]:
        nodes = [self.parse_and()]
        while self.at_keyword("or"):
            self.take()
            nodes.append(self.parse_and())
        return nodes[0] if len(nodes) == 1 else ("or", nodes)

    def parse_and(self) -> tuple[Any, ...]:
        nodes = [self.parse_not()]
        while self.at_keyword("and"):
            self.take()
            nodes.append(self.parse_not())
        return nodes[0] if len(nodes) == 1 else ("and", nodes)

    def parse_not(self) -> tuple[Any, ...]:
        if self.at_keyword("not"):
            self.take()
            return ("not", self.parse_not())
        return self.parse_comparison()

    def parse_comparison(self) -> tuple[Any, ...]:
        left = self.parse_primary()
        pairs: list[tuple[str, tuple[Any, ...]]] = []
        while True:
            token = self.peek()
            if token is None or token[0] != "op" or token[1] not in _COMPARATORS:
                break
            operator = self.take()[1]
            pairs.append((operator, self.parse_primary()))
        if not pairs:
            return left
        return ("compare", left, pairs)

    def parse_primary(self) -> tuple[Any, ...]:
        token = self.peek()
        if token is None:
            raise ExpressionError("unexpected end of expression")
        kind, value = token
        if kind == "op" and value == "(":
            self.take()
            inner = self.parse_or()
            closing = self.take()
            if closing != ("op", ")"):
                raise ExpressionError("unbalanced parentheses")
            return inner
        if kind in ("number", "string"):
            self.take()
            return ("literal", value)
        if kind == "name":
            self.take()
            lowered = value.lower()
            if lowered == "true":
                return ("literal", True)
            if lowered == "false":
                return ("literal", False)
            if lowered in ("null", "none"):
                return ("literal", None)
            if value in _KEYWORDS:
                raise ExpressionError(f"unexpected keyword {value!r}")
            return ("name", value)
        raise ExpressionError(f"unexpected token {value!r}")


def _eval(node: tuple[Any, ...], resolve: Callable[[str], Any]) -> Any:
    kind = node[0]
    if kind == "literal":
        return node[1]
    if kind == "name":
        return resolve(node[1])
    if kind == "not":
        return not _eval(node[1], resolve)
    if kind == "and":
        value: Any = None
        for child in node[1]:
            value = _eval(child, resolve)
            if not value:
                return value
        return value
    if kind == "or":
        value = None
        for child in node[1]:
            value = _eval(child, resolve)
            if value:
                return value
        return value
    if kind == "compare":
        left = _eval(node[1], resolve)
        for operator, right_node in node[2]:
            right = _eval(right_node, resolve)
            if not _compare(operator, left, right):
                return False
            left = right
        return True
    raise ExpressionError(f"unsupported expression node {kind!r}")


def _compare(operator: str, left: Any, right: Any) -> bool:
    if operator == "==":
        return left == right
    if operator == "!=":
        return left != right
    if left is None or right is None:
        raise ExpressionError("cannot order null values")
    try:
        if operator == "<":
            return left < right
        if operator == "<=":
            return left <= right
        if operator == ">":
            return left > right
        return left >= right
    except TypeError as exc:
        raise ExpressionError(f"cannot compare {left!r} and {right!r}: {exc}") from exc


def _parse(expression: str) -> tuple[Any, ...]:
    tokens = list(_tokenize(expression))
    if not tokens:
        raise ExpressionError("empty expression")
    return _Parser(tokens).parse()


def evaluate(
    expression: str,
    resolve: Callable[[str], Any],
    *,
    require_boolean: bool = False,
) -> bool:
    """Evaluate a ``when`` expression to its Python truth value.

    *resolve* maps a dotted reference to its value.  Expressions follow
    Python truthiness (``bool(value)``), and ``and``/``or`` short-circuit and
    return operands.  Pass ``require_boolean=True`` for the legacy strict
    check that the raw result is a real boolean.
    """
    node = _parse(expression)
    value = _eval(node, resolve)
    if require_boolean and not isinstance(value, bool):
        raise ExpressionError(
            f"expression evaluates to {type(value).__name__}, expected bool"
        )
    return bool(value)


def _names(node: tuple[Any, ...]) -> Iterator[str]:
    kind = node[0]
    if kind == "name":
        yield node[1]
    elif kind == "not":
        yield from _names(node[1])
    elif kind in ("and", "or"):
        for child in node[1]:
            yield from _names(child)
    elif kind == "compare":
        yield from _names(node[1])
        for _, right in node[2]:
            yield from _names(right)


def references(expression: str) -> list[str]:
    """Every reference path used by *expression* (validation helper)."""
    found: list[str] = []
    allowed = {"true", "false", "null", "none", "and", "or", "not"}
    for kind, value in _tokenize(expression):
        if kind == "name" and value.lower() not in allowed:
            found.append(value)
    return found


def validate(expression: str, is_known: Callable[[str], bool]) -> None:
    """Check syntax and that every reference is resolvable."""
    node = _parse(expression)
    for path in _names(node):
        if not is_known(path):
            raise ExpressionError(f"unknown reference {path!r} in when expression")
