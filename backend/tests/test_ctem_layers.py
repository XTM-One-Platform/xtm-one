# SPDX-License-Identifier: Apache-2.0

"""The CTEM modules depend one way (#7232, ``dev-docs/ctem-package.md``).

``data/ctem_layers.toml`` gives the order of the layers and the layer of each module.
``data/ctem_upward_imports.txt`` lists the imports that still go against that order, and
``data/ctem_cycles.txt`` the modules still in an import cycle. An import counts wherever it
is written, inside a function or under ``TYPE_CHECKING`` too: deferring it hides the cycle
and does not remove it.
"""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Collection, Mapping
from pathlib import Path

from tests import app_sources

DATA = Path(__file__).parent / "data"
LAYERS = tomllib.loads((DATA / "ctem_layers.toml").read_text(encoding="utf-8"))
SERVICES = app_sources.APP_DIR / "services"
PREFIX = "app.services."
#: How far the share of code in a cycle may fall before the recorded ceiling follows it, in points.
SLACK = 2.0


def _modules() -> dict[str, Path]:
    """Each CTEM module by its path under ``services/`` without the suffix, package files left out."""
    paths = [*SERVICES.glob("ctem_*.py"), *(SERVICES / "ctem").rglob("*.py")]
    return {p.relative_to(SERVICES).with_suffix("").as_posix(): p for p in paths if p.name != "__init__.py"}


def imported(tree: ast.AST, known: Collection[str], package: str = "") -> set[str]:
    """The modules of *known* that *tree* imports, at any depth; *package* resolves its relative imports."""
    names = {PREFIX + name.replace("/", "."): name for name in known}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {names[alias.name] for alias in node.names if alias.name in names}
        elif isinstance(node, ast.ImportFrom):
            source = node.module or ""
            if node.level:
                parts = package.split(".")
                source = ".".join([*parts[: len(parts) - node.level + 1], *filter(None, [node.module])])
            targets = {source, *(f"{source}.{alias.name}" for alias in node.names)}
            found |= {names[target] for target in targets if target in names}
    return found


def _package(path: Path) -> str:
    """The dotted package that holds *path*."""
    return ".".join(path.relative_to(app_sources.BACKEND_DIR).parts[:-1])


def in_cycles(graph: Mapping[str, set[str]]) -> set[str]:
    """The modules that reach themselves."""

    def reaches_itself(start: str) -> bool:
        seen: set[str] = set()
        todo = [start]
        while todo:
            for name in graph.get(todo.pop(), set()) - seen:
                seen.add(name)
                todo.append(name)
        return start in seen

    return {name for name in graph if reaches_itself(name)}


def _graph() -> dict[str, set[str]]:
    modules = _modules()
    return {name: imported(app_sources.tree(path), modules, _package(path)) - {name} for name, path in modules.items()}


def _layer_of() -> dict[str, str]:
    listed = {name: layer for layer, names in LAYERS["modules"].items() for name in names}
    return {name: listed.get(name) or name.split("/")[1] for name in _modules()}


def _defined_lines(tree: ast.Module) -> int:
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assign, ast.AnnAssign)
    return sum((node.end_lineno or node.lineno) - node.lineno + 1 for node in tree.body if isinstance(node, kinds))


def _listed(name: str) -> set[str]:
    lines = (DATA / name).read_text(encoding="utf-8").splitlines()
    assert lines == sorted(set(lines)), f"data/{name} is sorted, one entry a line"
    return set(lines)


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
    listed = _listed("ctem_upward_imports.txt")
    assert not upward - listed, "Imports a higher layer: move the shared definition down, or the caller up"
    assert not listed - upward, "No longer imported: take it off data/ctem_upward_imports.txt"


def test_no_module_joins_a_cycle() -> None:
    cyclic = in_cycles(_graph())
    listed = _listed("ctem_cycles.txt")
    assert not cyclic - listed, "Joins an import cycle: only a file split from a listed module may be added"
    assert not listed - cyclic, "Out of every cycle: take it off data/ctem_cycles.txt"


def test_the_code_in_a_cycle_only_shrinks() -> None:
    """A share, not a count: splitting a module adds one, and an ordinary change moves the lines."""
    lines = {name: _defined_lines(app_sources.tree(path)) for name, path in _modules().items()}
    share = 100 * sum(lines[name] for name in in_cycles(_graph())) / sum(lines.values())
    ceiling = LAYERS["cycle_share"]
    assert share <= ceiling, f"{share:.1f}% of the CTEM code is in an import cycle, over {ceiling}%"
    assert not ceiling or share > ceiling - SLACK, f"Lower cycle_share in data/ctem_layers.toml: {share:.1f}% now"


def test_a_settled_layer_imports_at_the_top() -> None:
    """Without a cycle, nothing forces a CTEM import inside a function."""
    layer = _layer_of()
    modules = _modules()
    deferred = {
        name
        for name, path in modules.items()
        if layer[name] in LAYERS["settled"]
        for node in app_sources.walk(app_sources.tree(path))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and imported(node, modules, _package(path))
    }
    assert not deferred, f"Import it at the top of the module: {sorted(deferred)}"


def test_only_these_modules_call_the_repairs() -> None:
    repairs = [name for name, layer in _layer_of().items() if layer == "repairs"]
    own = set(_modules().values())
    callers = {
        app_sources.relative(path)
        for path in app_sources.python_files()
        if path not in own
        and "ctem" in app_sources.source(path)
        and imported(app_sources.tree(path), repairs, _package(path))
    }
    assert callers == set(LAYERS["repair_callers"])


def test_each_form_of_an_import_is_seen() -> None:
    known = {"ctem_cases", "ctem/core/clock"}
    for line, name in (
        ("import app.services.ctem_cases", "ctem_cases"),
        ("from app.services import ctem_cases as cases", "ctem_cases"),
        ("def f():\n    from app.services.ctem_cases import as_utc", "ctem_cases"),
        ("from app.services.ctem.core import clock", "ctem/core/clock"),
        ("from app.services.ctem.core.clock import as_utc", "ctem/core/clock"),
        ("from .clock import as_utc", "ctem/core/clock"),
        ("from ..core import clock", "ctem/core/clock"),
    ):
        assert imported(ast.parse(line), known, "app.services.ctem.core") == {name}, line
    assert imported(ast.parse("from app.services import ctem_cases_store"), known) == set()


def test_every_module_of_a_cycle_is_found() -> None:
    graph = {"a": {"b"}, "b": {"a", "c"}, "c": {"d"}, "d": {"e"}, "e": {"c"}, "f": {"a"}, "g": set()}
    assert in_cycles(graph) == {"a", "b", "c", "d", "e"}
