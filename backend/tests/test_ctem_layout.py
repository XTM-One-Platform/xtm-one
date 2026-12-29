# SPDX-License-Identifier: Apache-2.0

"""Where CTEM code goes (#6849): a subject package under ``services/ctem/``, a vendor in its provider package.

``data/ctem_flat_modules.txt`` lists the ``services/ctem_*.py`` modules written before the package. It only
shrinks: a new module goes to ``services/ctem/<subject>/``, or to ``integrations/providers/<provider>/`` when it
knows a vendor, and a module moved out of the root leaves the list.

``data/ctem_provider_imports.txt`` lists what modules moved from the root already read in a provider package (#7232).
It only shrinks too: no other module of the package may name a provider.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests import app_sources

FLAT = Path(__file__).parent / "data" / "ctem_flat_modules.txt"
PROVIDER_IMPORTS = Path(__file__).parent / "data" / "ctem_provider_imports.txt"
PROVIDERS = "app.integrations.providers"


def test_the_flat_ctem_modules_only_shrink() -> None:
    listed = FLAT.read_text(encoding="utf-8").split()
    present = {p.name for p in (app_sources.APP_DIR / "services").glob("ctem_*.py")}
    assert not present - set(listed), "Put it in services/ctem/<subject>/, or in its provider package"
    assert not set(listed) - present, "Moved or removed: take it off data/ctem_flat_modules.txt"
    assert listed == sorted(set(listed))


def _provider_imports(tree: ast.AST) -> list[str]:
    """What *tree* imports of the provider packages, by statement or by name."""
    found: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and " " not in node.value:
            names = [node.value]
        found += [n.removeprefix(f"{PROVIDERS}.") for n in names if n == PROVIDERS or n.startswith(f"{PROVIDERS}.")]
    return found


def test_the_neutral_package_imports_no_other_provider() -> None:
    package = app_sources.APP_DIR / "services" / "ctem"
    listed = PROVIDER_IMPORTS.read_text(encoding="utf-8").splitlines()
    found = {
        f"{app_sources.relative(path)} {name}"
        for path in app_sources.python_files()
        if path.is_relative_to(package)
        for name in _provider_imports(app_sources.tree(path))
    }
    new = found - set(listed)
    assert not new, f"A provider declares itself (integrations/signal_sources.py, validation_platforms.py): {new}"
    assert not set(listed) - found, "No longer imported: take it off data/ctem_provider_imports.txt"
    assert listed == sorted(set(listed))


def test_each_form_of_a_provider_import_is_seen() -> None:
    for line, name in (
        ("import app.integrations.providers.picus", "picus"),
        ("from app.integrations.providers import picus", "picus"),
        ("from app.integrations.providers.picus import signals", "picus.signals"),
        ("load('app.integrations.providers.picus.signals')", "picus.signals"),
    ):
        assert _provider_imports(ast.parse(line)) == [name], line
    assert _provider_imports(ast.parse("from app.integrations import signal_sources")) == []
