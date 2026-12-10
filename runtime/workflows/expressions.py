"""Restricted expression evaluator for ``when``.

Only what ``09-workflow-format.md`` §4 allows:

* references (``steps.x.output``, ``steps.x.outputs.name``, ``inputs.y``,
  a ``map`` element name, or a reserved name),
* ``==``, ``!=``, ``<``, ``<=``, ``>``, ``>=``,
* ``and``, ``or``, ``not`` and parentheses,
* literals: strings, numbers, ``true``, ``false``, ``null``.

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
    def __init__(self, tokens: list[tuple[str, Any]], resolve: Callable[[str], Any]) -> None:
        self.tokens = tokens
        self.index = 0
        self.resolve = resolve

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

    def parse(self) -> Any:
        value = self.parse_or()
        if self.peek() is not None:
            raise ExpressionError(f"unexpected trailing token {self.peek()[1]!r}")
        return value

    def parse_or(self) -> Any:
        value = self.parse_and()
        while self.at_keyword("or"):
            self.take()
            right = self.parse_and()
            value = bool(value) or bool(right)
        return value

    def parse_and(self) -> Any:
        value = self.parse_not()
        while self.at_keyword("and"):
            self.take()
            right = self.parse_not()
            value = bool(value) and bool(right)
        return value

    def parse_not(self) -> Any:
        if self.at_keyword("not"):
            self.take()
            return not bool(self.parse_not())
        return self.parse_comparison()

    def parse_comparison(self) -> Any:
        left = self.parse_primary()
        token = self.peek()
        if token is not None and token[0] == "op" and token[1] in _COMPARATORS:
            operator = self.take()[1]
            right = self.parse_primary()
            return _compare(operator, left, right)
        return left

    def parse_primary(self) -> Any:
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
        if kind == "number":
            self.take()
            return value
        if kind == "string":
            self.take()
            return value
        if kind == "name":
            self.take()
            lowered = value.lower()
            if lowered == "true":
                return True
            if lowered == "false":
                return False
            if lowered in ("null", "none"):
                return None
            if value in _KEYWORDS:
                raise ExpressionError(f"unexpected keyword {value!r}")
            return self.resolve(value)
        raise ExpressionError(f"unexpected token {value!r}")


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


def evaluate(
    expression: str,
    resolve: Callable[[str], Any],
    *,
    require_boolean: bool = True,
) -> Any:
    """Evaluate a ``when`` expression.

    *resolve* maps a dotted reference to its value.  With
    ``require_boolean`` the result must be a real boolean, matching the
    definition rule that ``when`` is a boolean expression.
    """
    tokens = list(_tokenize(expression))
    if not tokens:
        raise ExpressionError("empty expression")
    value = _Parser(tokens, resolve).parse()
    if require_boolean and not isinstance(value, bool):
        raise ExpressionError(
            f"expression evaluates to {type(value).__name__}, expected bool"
        )
    return value


def references(expression: str) -> list[str]:
    """Every reference path used by *expression* (validation helper)."""
    found: list[str] = []
    allowed = {"true", "false", "null", "none", "and", "or", "not"}
    for kind, value in _tokenize(expression):
        if kind == "name" and value.lower() not in allowed:
            found.append(value)
    return found


def validate(expression: str, is_known: Callable[[str], bool]) -> None:
    """Check syntax and that every reference is resolvable.

    The evaluator runs with a resolver that records paths and returns a dummy
    boolean, so ``and``/``or``/``not``/comparisons stay type-correct.
    """
    seen: list[str] = []

    def resolve(path: str) -> Any:
        seen.append(path)
        if not is_known(path):
            raise ExpressionError(f"unknown reference {path!r} in when expression")
        return True

    tokens = list(_tokenize(expression))
    if not tokens:
        raise ExpressionError("empty expression")
    _Parser(tokens, resolve).parse()
    for path in seen:
        if not is_known(path):
            raise ExpressionError(f"unknown reference {path!r} in when expression")
