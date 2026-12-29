# SPDX-License-Identifier: Apache-2.0

"""Every name read from a CTEM module exists in it (#7232).

A name that was moved or removed fails only when the function that reads it runs, and a caller that
logs its errors hides it (#4558). Read here: the imports of a CTEM module anywhere in ``app/``,
``alembic/`` and ``scripts/``, the imports of the application written in a CTEM module, the names read
through an imported CTEM module (``case_merge.merge_cases``), and the modules named by a string.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import app_sources

ROOTS = tuple(app_sources.BACKEND_DIR / name for name in ("app", "alembic", "scripts"))
CTEM = re.compile(r"app\.services\.ctem(_\w+|\.[\w.]+)?")
#: A string that is only a dotted path of the application: a module resolved at run time.
DOTTED = re.compile(r"app(\.[A-Za-z_]\w*)+")


def missing(module: str, name: str | None = None) -> str | None:
    """What *module*, or *name* in it, lacks; ``None`` when both exist."""
    try:
        loaded = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        return f"{module} does not load: {exc}"
    if name is None or name == "*" or hasattr(loaded, name):
        return None
    if hasattr(loaded, "__path__") and importlib.util.find_spec(f"{module}.{name}"):
        return None
    return f"{module} has no {name}"


def imports(tree: ast.AST, package: str) -> Iterator[tuple[int, str, str | None]]:
    """The line, module and name of each import of *tree*, at any depth; *package* resolves the relative ones."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, None
        elif isinstance(node, ast.ImportFrom):
            source = node.module or ""
            if node.level:
                parts = package.split(".")
                source = ".".join([*parts[: len(parts) - node.level + 1], *filter(None, [node.module])])
            for alias in node.names:
                yield node.lineno, source, alias.name


def touches_ctem(module: str, name: str | None) -> bool:
    return bool(CTEM.fullmatch(module) or (name and CTEM.fullmatch(f"{module}.{name}")))


def attribute_reads(tree: ast.AST, package: str) -> Iterator[tuple[int, str, str]]:
    """The line, module and name of each ``module.name`` of *tree* whose module is an imported CTEM one.

    An alias the file also binds to something else (a parameter, a variable) is left out: which one a
    read means is not known here.
    """
    modules: dict[str, set[str]] = {}
    other: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias, (_line, module, name) in zip(node.names, imports(ast.Module([node], []), package), strict=True):
                full = f"{module}.{name}" if name else module
                bound = alias.asname or alias.name
                if CTEM.fullmatch(full) and missing(full) is None:
                    modules.setdefault(bound, set()).add(full)
                else:
                    other.add(bound)
        elif isinstance(node, ast.arg):
            other.add(node.arg)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            other.add(node.id)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id not in other:
            found = modules.get(node.value.id, set())
            if len(found) == 1:
                yield node.lineno, next(iter(found)), node.attr


def named_modules(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """The line and text of each string of *tree* that is only a dotted path of the application."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and DOTTED.fullmatch(node.value):
            yield node.lineno, node.value


def _files() -> Iterator[tuple[Path, str, str]]:
    """Each file that names CTEM, its own dotted name and the package that holds it."""
    for root in ROOTS:
        for path in app_sources.python_files(root):
            if "ctem" in app_sources.source(path):
                parts = path.relative_to(app_sources.BACKEND_DIR).with_suffix("").parts
                yield path, ".".join(parts).removesuffix(".__init__"), ".".join(parts[:-1])


def test_every_import_that_touches_ctem_resolves() -> None:
    wrong: list[str] = []
    read = 0
    for path, own, package in _files():
        inside = bool(CTEM.fullmatch(own))
        for line, module, name in imports(app_sources.tree(path), package):
            if touches_ctem(module, name) or (inside and module.split(".")[0] == "app"):
                read += 1
                if why := missing(module, name):
                    wrong.append(f"{app_sources.relative(path, app_sources.BACKEND_DIR)}:{line} {why}")
    assert read > 1000, "The scan reads the imports of the CTEM modules"
    assert not wrong, "Imports a name that does not exist:\n" + "\n".join(sorted(wrong))


def test_every_name_read_through_a_ctem_module_exists() -> None:
    wrong: list[str] = []
    read = 0
    for path, _own, package in _files():
        for line, module, name in attribute_reads(app_sources.tree(path), package):
            read += 1
            if why := missing(module, name):
                wrong.append(f"{app_sources.relative(path, app_sources.BACKEND_DIR)}:{line} {why}")
    assert read > 1000, "The scan reads the names taken from the CTEM modules"
    assert not wrong, "Reads a name that does not exist:\n" + "\n".join(sorted(wrong))


def test_every_module_named_by_a_string_resolves() -> None:
    wrong: list[str] = []
    read = 0
    for path, own, _package in _files():
        for line, value in named_modules(app_sources.tree(path)):
            if not (CTEM.fullmatch(own) or CTEM.match(value)):
                continue
            read += 1
            module, _dot, name = value.rpartition(".")
            if missing(value) and missing(module, name):
                wrong.append(f"{app_sources.relative(path, app_sources.BACKEND_DIR)}:{line} {value}")
    assert read, "PASS_MODULES of ctem_pass_release names its modules by string"
    assert not wrong, "Names a module that does not exist:\n" + "\n".join(sorted(wrong))


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("from app.services import ctem_gone", "app.services has no ctem_gone"),
        ("def f():\n    from app.services.ctem.cases.cases import gone", "app.services.ctem.cases.cases has no gone"),
        ("import app.services.ctem_gone", "app.services.ctem_gone does not load"),
        ("from ..core import gone", "app.services.ctem.core has no gone"),
        ("from ..core import deadline", None),
        ("from app.services.ctem.cases import cases", None),
    ],
)
def test_a_name_that_is_gone_is_found(line: str, found: str | None) -> None:
    ((_line, module, name),) = imports(ast.parse(line), "app.services.ctem.cases")
    assert touches_ctem(module, name)
    why = missing(module, name)
    assert why is None if found is None else why is not None and why.startswith(found)


def test_a_name_read_through_a_module_is_found_unless_the_alias_is_bound_again() -> None:
    read = "from app.services.ctem.cases import cases as rules\nrules.gone\n"
    assert list(attribute_reads(ast.parse(read), "")) == [(2, "app.services.ctem.cases.cases", "gone")]
    assert missing("app.services.ctem.cases.cases", "gone")
    assert not list(attribute_reads(ast.parse(read + "def f(rules):\n    return rules.other\n"), ""))
