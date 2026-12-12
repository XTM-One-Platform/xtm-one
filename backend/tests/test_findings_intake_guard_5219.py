# SPDX-License-Identifier: Apache-2.0

"""#5219 (replaces the #5173 layer-before-lock path): no inventory read path records a finding.

Every findings source has its own reader and schedule (``ctem_scanner_findings`` for the scanners and Defender,
``ctem_code_findings_sync`` for GitHub and GitLab): an asset sync, an import or an agent write of assets never
calls the findings recorder, so a busy asset lock or a sync left unconfigured never loses or blocks a finding.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "app"

#: The inventory read and write paths: none may reach the findings recorder.
INVENTORY_MODULES = (
    "services/organization_context_import.py",
    "services/organization_context_sync.py",
    "services/organization_context_code.py",
    "services/organization_context_microsoft.py",
    "services/organization_asset_store.py",
    "services/builtin_tools/organization_context_write.py",
    "api/v1/organization_context.py",
)
#: The recorder entry points of the findings layer and the CTEM signals.
RECORDERS = frozenset({"record_findings", "record_layer", "keep_findings_layer", "record_committed"})


def _called_names(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                names.add(func.attr)
            elif isinstance(func, ast.Name):
                names.add(func.id)
    return names


@pytest.mark.parametrize("module", INVENTORY_MODULES)
def test_no_inventory_path_calls_the_findings_recorder(module: str) -> None:
    path = APP / module
    if not path.exists():
        pytest.skip(f"{module} not in this checkout")
    assert not (_called_names(path) & RECORDERS), f"{module} records findings: a findings reader owns that"


def test_the_import_module_has_no_findings_layer_step() -> None:
    from app.services import organization_context_import as imp

    assert not hasattr(imp, "keep_findings_layer")
    assert not hasattr(imp, "_findings_integration_id")


def test_the_code_findings_readers_are_scheduled_with_the_scanners() -> None:
    source = (APP / "services/ctem_background_passes.py").read_text(encoding="utf-8")
    assert "ctem_code_findings_sync.scheduled_pass" in source
