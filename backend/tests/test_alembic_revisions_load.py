"""Every Alembic revision file loads the way Alembic itself loads it.

Alembic imports a revision file with ``alembic.util.pyfiles.load_module_py``,
which never registers the module in ``sys.modules``. Code that looks its own
module up there at import time (a ``@dataclass`` over string annotations, for
example) raises only under Alembic, so a unit test that imports the file with
``importlib`` passes while ``alembic stamp head`` on a fresh database fails
(xtm-one #5338, ejected from the merge queue on ``u5257presv101``).

Building the revision map here loads every file through that same path, so the
pull request CI catches it before the merge queue's Migrations job does.
"""

from __future__ import annotations

import ast
import pathlib

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"


def test_every_revision_loads_through_the_alembic_script_directory():
    from alembic.script import ScriptDirectory

    from app.core.migrations import _build_alembic_config

    script = ScriptDirectory.from_config(_build_alembic_config())
    revisions = list(script.walk_revisions(base="base", head="heads"))
    files = [path for path in VERSIONS.glob("*.py") if path.name != "__init__.py"]
    assert len(revisions) == len(files)
    assert len(script.get_heads()) == 1


def _uses_dataclass(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "dataclasses":
            return True
        if isinstance(node, ast.Import) and any(alias.name == "dataclasses" for alias in node.names):
            return True
    return False


def test_no_revision_declares_a_dataclass():
    offenders = sorted(
        path.name for path in VERSIONS.glob("*.py") if _uses_dataclass(ast.parse(path.read_text(encoding="utf-8")))
    )
    assert offenders == [], f"dataclasses fail under Alembic's loader, use a plain class: {offenders}"
