# SPDX-License-Identifier: Apache-2.0

"""An OData ``$filter`` split into the alternatives its ``or`` joins.

A service can accept ``or`` and still drop matches without an error. A tool that cannot
trust it sends one request per alternative and merges the answers. The split works on the
parsed expression, never on the text ``" or "``, which a quoted value can hold, and it
knows no property name: every ``or`` is split the same way.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_TOKEN = re.compile(r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<mark>[(),])|(?P<word>[^\s'(),]+))")
#: Parentheses and ``not`` deeper than this are refused.
_MAX_DEPTH = 30


class ODataFilterError(ValueError):
    """The expression cannot be split; the message says why and how to write it."""


@dataclass(frozen=True)
class _Token:
    kind: str
    text: str
    start: int
    end: int


def _tokens(expression: str) -> list[_Token]:
    tokens: list[_Token] = []
    position, end = 0, len(expression.rstrip())
    while position < end:
        match = _TOKEN.match(expression, position)
        if match is None or match.lastgroup is None:
            raise ODataFilterError(f"a quote is not closed at {expression[position:].strip()[:60]}")
        kind = match.lastgroup
        tokens.append(_Token(kind, match[kind], match.start(kind), match.end(kind)))
        position = match.end()
    return tokens


class _Splitter:
    """Recursive descent over ``or`` / ``and`` / ``not`` / parentheses.

    Each method returns the alternatives of what it read. No alternative holds an ``or``,
    so they join with ``and`` as they are.
    """

    def __init__(self, expression: str, limit: int) -> None:
        self.expression = expression
        self.limit = limit
        self.tokens = _tokens(expression)
        self.position = 0
        self.expanded_in = False

    def split(self) -> list[str]:
        alternatives = self._disjunction(0)
        if self.position < len(self.tokens):
            raise self._unreadable()
        return alternatives

    def _unreadable(self) -> ODataFilterError:
        if self.position < len(self.tokens):
            return ODataFilterError(f"it cannot be read at {self.expression[self.tokens[self.position].start :][:60]}")
        return ODataFilterError("it ends too early: a condition or a closing parenthesis is missing")

    def _bounded(self, alternatives: list[str]) -> list[str]:
        distinct = list(dict.fromkeys(alternatives))
        if len(distinct) > self.limit:
            raise ODataFilterError(
                f"it stands for more than {self.limit} alternatives ('or', 'in'), one request each; "
                f"split it into several calls of at most {self.limit}"
            )
        return distinct

    def _is(self, text: str, *, ahead: int = 0) -> bool:
        index = self.position + ahead
        if index >= len(self.tokens):
            return False
        token = self.tokens[index]
        return token.kind != "string" and token.text.lower() == text

    def _take(self, text: str) -> bool:
        if self._is(text):
            self.position += 1
            return True
        return False

    def _at_end_of_term(self) -> bool:
        return self.position >= len(self.tokens) or self._is("or") or self._is("and") or self._is(")")

    def _disjunction(self, depth: int) -> list[str]:
        alternatives = self._conjunction(depth)
        while self._take("or"):
            alternatives = self._bounded(alternatives + self._conjunction(depth))
        return alternatives

    def _conjunction(self, depth: int) -> list[str]:
        alternatives = self._term(depth)
        while self._take("and"):
            others = self._term(depth)
            alternatives = self._bounded([f"{left} and {right}" for left in alternatives for right in others])
        return alternatives

    def _term(self, depth: int) -> list[str]:
        if depth > _MAX_DEPTH:
            raise ODataFilterError(f"it nests more than {_MAX_DEPTH} levels")
        if self._take("not"):
            negated = self._term(depth + 1)
            if len(negated) > 1:
                raise ODataFilterError(
                    "an 'or' or 'in' under 'not' cannot be split into one request each; "
                    "name the wanted values with 'eq' or 'in' instead"
                )
            return [f"not ({negated[0]})"]
        start = self.position
        if self._take("("):
            alternatives = self._disjunction(depth + 1)
            if not self._take(")"):
                raise self._unreadable()
            if self._at_end_of_term():
                return alternatives
            # The parentheses held the operand of a comparison, not conditions.
            self.position = start
        return self._condition()

    def _condition(self) -> list[str]:
        """One comparison or function call, its own parentheses included; ``in`` becomes equalities."""
        start, opened, in_at = self.position, 0, -1
        while self.position < len(self.tokens) and (opened or not self._at_end_of_term()):
            if self._is("("):
                opened += 1
            elif self._is(")"):
                opened -= 1
            elif opened and self._is("or"):
                raise ODataFilterError(
                    "an 'or' inside a function or a comparison cannot be split into one request each; "
                    "make one call per value"
                )
            elif not opened and self.position > start and self._is("in") and self._is("(", ahead=1):
                in_at = self.position
            self.position += 1
        if opened or self.position == start:
            raise self._unreadable()
        if in_at < 0:
            return [self._text(start, self.position)]
        return self._equalities(self._text(start, in_at), in_at + 2, self.position)

    def _text(self, start: int, end: int) -> str:
        return self.expression[self.tokens[start].start : self.tokens[end - 1].end]

    def _equalities(self, operand: str, first: int, end: int) -> list[str]:
        """``operand in (a, b)`` as ``operand eq a``, ``operand eq b``; the list is tokens *first* to *end*."""
        items = self.tokens[first:end]
        values, marks = items[::2], items[1::2]
        separators = [mark.text for mark in marks if mark.kind == "mark"]
        if any(value.kind == "mark" for value in values) or separators != [","] * (len(values) - 1) + [")"]:
            raise ODataFilterError(f"write the list as {operand} in ('A','B')")
        self.expanded_in = True
        return self._bounded([f"{operand} eq {value.text}" for value in values])


def uses_operator(expression: str, operator: str) -> bool:
    """Whether *expression* holds *operator* (``ne``) outside its quoted values.

    For a service that does not apply an operator it accepts. Raises
    :class:`ODataFilterError` when a quote is not closed.
    """
    return any(token.kind == "word" and token.text.lower() == operator for token in _tokens(expression))


def split_alternatives(expression: str, *, limit: int) -> list[str]:
    """The conditions *expression* is the ``or`` of, each without an ``or``, at most *limit*.

    ``(A or B) and C`` gives ``A and C`` and ``B and C``; ``p in ('A','B')`` gives one
    ``eq`` per value. An expression with neither comes back as given. Raises
    :class:`ODataFilterError` when it cannot be read or split.
    """
    splitter = _Splitter(expression, limit)
    alternatives = splitter.split()
    if len(alternatives) == 1 and not splitter.expanded_in and not any(t.text.lower() == "or" for t in splitter.tokens):
        return [expression]
    return alternatives
