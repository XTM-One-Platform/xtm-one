"""Cases open only from a signal or a split (#1529): no other code path builds a ``CtemCase``.

A CTEM case enters the loop two ways: ``case_open.open_from_signal``
(a signal the scope gate kept, recorded by a person, an agent, a listener or a
source reader, or one a person chose over the gate, #7337) and ``ctem_cases_store.create_manual_case`` (a person or
``create_ctem_case`` splits issues out). ``ctem_case_demo.clone_case`` builds a
demo copy outside the loop (#3475). A PIR desk draft or rule that names no
threat opens no case any more (#5875 D): its card stays outside cases. A source recompute records signals; it
never writes a case itself. This tripwire reads the backend source.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

#: The only functions allowed to construct a ``CtemCase`` row.
ALLOWED = {
    ("services/ctem/cases/case_open.py", "open_from_signal"),
    ("services/ctem/cases/cases_store.py", "create_manual_case"),
    # A demo copy (#3475): an administrator clones a case to stage a walkthrough;
    # the copy carries demo=True and stays outside the loop.
    ("services/ctem/cases/case_demo.py", "clone_case"),
}


def _constructions() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "CtemCase":
                    found.add((path.relative_to(APP).as_posix(), func.name))
    return found


def test_only_open_from_signal_and_the_split_create_a_case() -> None:
    assert _constructions() == ALLOWED


def test_only_a_request_of_a_person_overrides_the_gate() -> None:
    """#7337: ``open_from_signal(by=...)`` passes the holds of the gate: the opening by hand alone gives it."""
    callers: set[tuple[str, str]] = set()
    for path in APP.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "open_from_signal(" not in source:
            continue
        for func in ast.walk(ast.parse(source)):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "attr", getattr(node.func, "id", "")) == "open_from_signal"
                    and any(keyword.arg == "by" for keyword in node.keywords)
                ):
                    callers.add((path.relative_to(APP).as_posix(), func.name))
    assert callers == {("services/ctem/cases/manual_opening.py", "_open_one")}


def test_a_source_read_never_writes_the_source_read_reason() -> None:
    """The pre-signal recompute announced its cases with reason "source read"; nothing writes it any more."""
    offenders = [
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if 'reason="source read"' in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
