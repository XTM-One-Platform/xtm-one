# SPDX-License-Identifier: Apache-2.0

"""Where CTEM code goes (#6849): a subject package under ``services/ctem/``, a vendor in its provider package.

``data/ctem_flat_modules.txt`` lists the ``services/ctem_*.py`` modules written before the package. It only
shrinks: a new module goes to ``services/ctem/<subject>/``, or to ``integrations/providers/<provider>/`` when it
knows a vendor, and a module moved out of the root leaves the list.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests import app_sources

FLAT = Path(__file__).parent / "data" / "ctem_flat_modules.txt"
PROVIDERS = "app.integrations.providers"


def test_the_flat_ctem_modules_only_shrink() -> None:
    listed = FLAT.read_text(encoding="utf-8").split()
    present = {p.name for p in (app_sources.APP_DIR / "services").glob("ctem_*.py")}
    assert not present - set(listed), "Put it in services/ctem/<subject>/, or in its provider package"
    assert not set(listed) - present, "Moved or removed: take it off data/ctem_flat_modules.txt"
    assert listed == sorted(set(listed))


def _provider_imports(tree: ast.AST) -> list[int]:
    """The lines of *tree* that import a provider package, by statement or by name."""
    found: list[int] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and " " not in node.value:
            names = [node.value]
        if any(name == PROVIDERS or name.startswith(f"{PROVIDERS}.") for name in names):
            found.append(node.lineno)  # type: ignore[attr-defined]
    return found


def test_the_neutral_package_imports_no_provider() -> None:
    package = app_sources.APP_DIR / "services" / "ctem"
    found = {
        app_sources.relative(path): lines
        for path in app_sources.python_files()
        if path.is_relative_to(package) and (lines := _provider_imports(app_sources.tree(path)))
    }
    assert not found, f"A provider declares itself (integrations/signal_sources.py, validation_platforms.py): {found}"


def test_each_form_of_a_provider_import_is_seen() -> None:
    for line in (
        "import app.integrations.providers.picus",
        "from app.integrations.providers import picus",
        "from app.integrations.providers.picus import signals",
        "load('app.integrations.providers.picus.signals')",
    ):
        assert _provider_imports(ast.parse(line)) == [1], line
    assert _provider_imports(ast.parse("from app.integrations import signal_sources")) == []
