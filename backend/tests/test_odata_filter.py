"""An OData filter is split on its parsed ``or``, never on the text."""

from __future__ import annotations

import pytest

from app.integrations.odata_filter import ODataFilterError, split_alternatives, uses_operator


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        # Neither ``or`` nor ``in``: as given, spacing included.
        ("a eq 'x'  and  b eq 'y'", ["a eq 'x'  and  b eq 'y'"]),
        ("not (contains(a,'x') and b eq 1)", ["not (contains(a,'x') and b eq 1)"]),
        ("a eq 'x or y' and b eq 'it''s in (z) or (t)'", ["a eq 'x or y' and b eq 'it''s in (z) or (t)'"]),
        ("(a add 1) gt 2", ["(a add 1) gt 2"]),
        ("a eq 'x' or b eq 'y or z'", ["a eq 'x'", "b eq 'y or z'"]),
        ("a eq 1 OR b eq 2", ["a eq 1", "b eq 2"]),
        # ``and`` binds tighter than ``or``.
        ("a eq 1 or b eq 2 and c eq 3", ["a eq 1", "b eq 2 and c eq 3"]),
        ("(a eq 1 or b eq 2) and c eq 3", ["a eq 1 and c eq 3", "b eq 2 and c eq 3"]),
        ("a eq 1 or (b eq 2 or (c eq 3))", ["a eq 1", "b eq 2", "c eq 3"]),
        ("a eq 1 or a eq 1", ["a eq 1"]),
        ("not (a eq 1) or b eq 2", ["not (a eq 1)", "b eq 2"]),
        ("tolower(a) in ('x', 'y,z')", ["tolower(a) eq 'x'", "tolower(a) eq 'y,z'"]),
        ("a in (1,2) and b eq 3", ["a eq 1 and b eq 3", "a eq 2 and b eq 3"]),
        ("d ge 2026-01-01T00:00:00Z or a eq 1", ["d ge 2026-01-01T00:00:00Z", "a eq 1"]),
    ],
)
def test_split(expression: str, expected: list[str]) -> None:
    assert split_alternatives(expression, limit=5) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("a ne 'x'", True),
        ("a eq 1 and (b NE 2 or c eq 3)", True),
        ("not (a ne'x')", True),
        ("a eq 'b ne c'", False),
        ("a eq 'it''s ne b' and ne_state eq 1", False),
        ("contains(a,'ne')", False),
    ],
)
def test_uses_operator_reads_tokens_not_text(expression: str, expected: bool) -> None:
    assert uses_operator(expression, "ne") is expected


@pytest.mark.parametrize(
    "expression",
    [
        "a eq 1 or",
        "or a eq 1",
        "(a eq 1",
        "a eq 1)",
        "a eq 1) or (b eq 2",
        "()",
        "a eq 'x",
        "a in ()",
        "a in ('x',)",
        "a in ('x' 'y')",
        "a in ('x') eq true",
        "not (a in ('x','y'))",
        "f(a eq 1 or b eq 2)",
        "(" * 100 + "a eq 1" + ")" * 100,
        "not " * 5000 + "a eq 1",
        "(a eq 1 or a eq 2 or a eq 3) and (b eq 1 or b eq 2)",
    ],
)
def test_refused(expression: str) -> None:
    with pytest.raises(ODataFilterError):
        split_alternatives(expression, limit=5)
