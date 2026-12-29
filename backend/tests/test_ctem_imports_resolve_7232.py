# SPDX-License-Identifier: Apache-2.0

"""Every import that touches a CTEM module names something that exists (#7232).

Most imports between CTEM modules are written inside functions, so a name that was moved or
removed fails only when that function runs, and a caller that logs its errors hides it (#4558).
Read here: the imports of a CTEM module anywhere in ``app/``, ``alembic/`` and ``scripts/``, the
imports of the application written in a CTEM module, and the modules named by a string.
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
