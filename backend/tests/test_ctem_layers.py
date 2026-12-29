# SPDX-License-Identifier: Apache-2.0

"""The CTEM modules depend one way (#7232, ``dev-docs/ctem-package.md``).

``data/ctem_layers.toml`` gives the order of the layers and the layer of each module.
``data/ctem_upward_imports.txt`` lists the imports that still go against that order. Both
only shrink. An import counts wherever it is written, inside a function too: deferring
it hides the cycle and does not remove it. An import under ``TYPE_CHECKING`` counts as well.
"""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

from tests import app_sources

DATA = Path(__file__).parent / "data"
LAYERS = tomllib.loads((DATA / "ctem_layers.toml").read_text(encoding="utf-8"))
UPWARD = DATA / "ctem_upward_imports.txt"
SERVICES = app_sources.APP_DIR / "services"
PREFIX = "app.services."


def _modules() -> dict[str, Path]:
    """Each CTEM module by its path under ``services/`` without the suffix, package files left out."""
    paths = [*SERVICES.glob("ctem_*.py"), *(SERVICES / "ctem").rglob("*.py")]
    return {p.relative_to(SERVICES).with_suffix("").as_posix(): p for p in paths if p.name != "__init__.py"}


def imported(tree: ast.Module, known: Iterable[str]) -> set[str]:
    """The modules of *known* that *tree* imports, at any depth."""
    names = {PREFIX + name.replace("/", "."): name for name in known}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {names[alias.name] for alias in node.names if alias.name in names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            targets = {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
            found |= {names[target] for target in targets if target in names}
    return found


def largest_cycle(graph: Mapping[str, set[str]]) -> set[str]:
    """The largest set of modules that all reach each other; empty without a cycle."""

    def reached(start: str, edges: Mapping[str, set[str]]) -> set[str]:
        seen: set[str] = set()
        todo = [start]
        while todo:
            for name in edges.get(todo.pop(), set()) - seen:
                seen.add(name)
                todo.append(name)
        return seen

    back: dict[str, set[str]] = {}
    for name, targets in graph.items():
        for target in targets:
            back.setdefault(target, set()).add(name)
    largest: set[str] = set()
    left = set(graph)
    while left:
        start = min(left)
        cycle = reached(start, graph) & reached(start, back)
        largest = max(largest, cycle, key=len)
        left -= cycle | {start}
    return largest


def _graph() -> dict[str, set[str]]:
    modules = _modules()
    return {name: imported(app_sources.tree(path), modules) - {name} for name, path in modules.items()}


def _layer_of() -> dict[str, str]:
    listed = {name: layer for layer, names in LAYERS["modules"].items() for name in names}
    return {name: listed.get(name) or name.split("/")[1] for name in _modules()}


def test_every_module_has_one_layer() -> None:
    order = LAYERS["order"]
    listed = [name for names in LAYERS["modules"].values() for name in names]
    assert set(LAYERS["modules"]) <= set(order)
    assert len(listed) == len(set(listed)), "A module is listed in two layers"
    modules = _modules()
    assert not set(listed) - set(modules), "Moved or removed: take it off data/ctem_layers.toml"
    flat = {name for name in modules if name.startswith("ctem_")}
    assert not flat - set(listed), "Put a new module in services/ctem/<layer>/"
    wrong = {name for name, layer in _layer_of().items() if layer not in order}
    assert not wrong, f"The folder is not a layer of data/ctem_layers.toml: {sorted(wrong)}"


def test_no_new_import_goes_up() -> None:
    rank = {layer: index for index, layer in enumerate(LAYERS["order"])}
    layer = _layer_of()
    upward = {f"{a} {b}" for a, targets in _graph().items() for b in targets if rank[layer[a]] < rank[layer[b]]}
    listed = UPWARD.read_text(encoding="utf-8").splitlines()
    assert listed == sorted(set(listed))
    assert not upward - set(listed), "Imports a higher layer: move the shared definition down, or the caller up"
    assert not set(listed) - upward, "No longer imported: take it off data/ctem_upward_imports.txt"


def test_the_import_cycle_only_shrinks() -> None:
    size = len(largest_cycle(_graph()))
    assert size <= LAYERS["cycle"], "A new import or module joins the CTEM import cycle"
    assert size == LAYERS["cycle"], f"The cycle shrank: set cycle = {size} in data/ctem_layers.toml"


def test_each_form_of_an_import_is_seen() -> None:
    known = {"ctem_cases", "ctem/core/clock"}
    for line, name in (
        ("import app.services.ctem_cases", "ctem_cases"),
        ("from app.services import ctem_cases as cases", "ctem_cases"),
        ("def f():\n    from app.services.ctem_cases import as_utc", "ctem_cases"),
        ("from app.services.ctem.core import clock", "ctem/core/clock"),
        ("from app.services.ctem.core.clock import as_utc", "ctem/core/clock"),
    ):
        assert imported(ast.parse(line), known) == {name}, line
    assert imported(ast.parse("from app.services import ctem_cases_store"), known) == set()


def test_the_largest_cycle_is_found() -> None:
    graph = {"a": {"b"}, "b": {"a", "c"}, "c": {"d"}, "d": {"e"}, "e": {"c"}, "f": {"a"}}
    assert largest_cycle(graph) == {"c", "d", "e"}
    assert largest_cycle({"a": {"b"}, "b": set()}) == set()
