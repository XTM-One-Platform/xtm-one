# SPDX-License-Identifier: Apache-2.0

"""Reading a GraphQL document without executing it: what a query-only tool needs before it sends one.

Shared by every provider whose agents may write their own query (GitHub, Horizon3 NodeZero): the guard
reads the document's tokens, so a mutation is found wherever it sits, and a name inside a string or a
comment is never mistaken for a field.
"""

from __future__ import annotations

import re

#: Top-level definitions a query-only document may hold.
_READ_DEFINITIONS = frozenset({"query", "fragment"})

#: One lexical token of a GraphQL document, or a span the guard skips. Block
#: strings come before plain strings so ``\"\"\"`` is never read as ``""``.
TOKEN = re.compile(
    r'(?P<skip>[\s,\ufeff]+|#[^\n\r]*|"""(?:\\"""|[^"]|"(?!""))*"""|"(?:\\.|[^"\\\n\r])*")'
    r"|(?P<name>[_A-Za-z][_0-9A-Za-z]*)"
    r"|(?P<punct>[{}()])"
    r"|(?P<other>.)",
    re.DOTALL,
)


def document_names(document: str) -> set[str]:
    """Every name of *document* outside strings and comments: fields, aliases, arguments, types."""
    return {m.group() for m in TOKEN.finditer(document or "") if m.lastgroup == "name"}


def read_only_refusal(document: str) -> str | None:
    """Why *document* is not a query-only GraphQL document, or ``None`` when it is.

    Each top-level definition must be a ``query`` operation, the ``{ ... }``
    query shorthand or a ``fragment``. Names inside strings, block strings and
    comments are skipped, so a mutation is found wherever it sits and a field
    or argument named ``mutation`` inside a selection is not mistaken for one.
    A document the guard cannot read (unbalanced braces, no operation) is
    refused too: the doubt is never sent.
    """
    braces = parens = 0
    expect_definition = True
    operations = 0
    for match in TOKEN.finditer(document or ""):
        kind = match.lastgroup
        if kind == "skip":
            continue
        text = match.group()
        if expect_definition:
            if kind == "name":
                if text not in _READ_DEFINITIONS:
                    return f"a top-level '{text}' definition"
                operations += text == "query"
                expect_definition = False
                continue
            if text == "{":
                operations += 1
                expect_definition = False
            else:
                return f"an unexpected '{text}' at the top level"
        if text == "{":
            braces += 1
        elif text == "}":
            braces -= 1
            if braces < 0:
                return "unbalanced braces"
            if braces == 0 and parens == 0:
                expect_definition = True
        elif text == "(":
            parens += 1
        elif text == ")":
            parens -= 1
            if parens < 0:
                return "unbalanced parentheses"
    if braces or parens:
        return "an unfinished document"
    if not operations:
        return "no query operation"
    return None
