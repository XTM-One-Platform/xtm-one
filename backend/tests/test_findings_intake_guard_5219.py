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
    "services/inventory/platform_import.py",
    "services/inventory/sync.py",
    "services/inventory/connectors/code.py",
    "services/inventory/connectors/microsoft.py",
    "services/inventory/connectors/openaev.py",
    "services/inventory/connectors/opencrq.py",
    "services/inventory/connectors/opencti.py",
    "services/inventory/connectors/reading.py",
    "integrations/providers/openaev/inventory_reads.py",
    "integrations/providers/opencrq/primary_assets.py",
    "integrations/providers/opencrq/supporting_assets.py",
    "integrations/providers/opencti/systems.py",
    "services/inventory/asset_store.py",
    "services/builtin_tools/organization_write.py",
    "api/v1/organization_profile.py",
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
    from app.services.inventory import platform_import as imp

    assert not hasattr(imp, "keep_findings_layer")
    assert not hasattr(imp, "_findings_integration_id")


#: S3 audit of every endpoint source of the inventory: the findings reader that owns its findings, apart from
#: any inventory sync, or ``None`` when the source carries no finding (inventory only). runZero's unknown
#: assets are a drift computed from the inventory itself (``providers/runzero/signals.py``), not a source finding.
#: A provider's own name: the read its package declares (#7208).
FINDINGS_OWNER: dict[str, str | None] = {
    "intune": None,
    "defender": "ctem_scanner_findings",
    "tanium": None,
    "github": "ctem_code_findings_sync",
    "gitlab": "ctem_code_findings_sync",
    "wiz": "wiz",
    "aws": None,
    "azure": None,
    "gcp": None,
    "tenable": "ctem_scanner_findings",
    "kubernetes": None,
    "sentinelone": "ctem_scanner_findings",
    "runzero": None,
    "snyk": "snyk",
}


def test_every_endpoint_source_is_audited() -> None:
    """A new endpoint source names its findings reader here (or none) before it ships."""
    from app.services.inventory.asset_store import ENDPOINT_SOFTWARE_FORMATS

    assert set(FINDINGS_OWNER) == set(ENDPOINT_SOFTWARE_FORMATS)


@pytest.mark.parametrize("source", sorted(k for k, v in FINDINGS_OWNER.items() if v))
def test_each_findings_owner_is_scheduled_apart_from_the_inventory(source: str) -> None:
    owner = FINDINGS_OWNER[source]
    passes = (APP / "services/ctem/scheduling/background_passes.py").read_text(encoding="utf-8")
    calls = (f"{owner}.scheduled_pass", f'reads.start("{owner}")', f'reads.read_in_pass("{owner}", ')
    assert any(call in passes for call in calls)
    if owner == "ctem_scanner_findings":
        from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

        assert source in ctem_scanner_findings.READERS


def test_no_inventory_read_or_plan_carries_findings() -> None:
    """The read, the plan and the Defender read have no findings field: nothing can ride an inventory sync."""
    import dataclasses

    from app.services.inventory import platform_import as imp
    from app.services.inventory.connectors import microsoft as mde

    for cls in (imp.ReadResult, imp.ImportPlan, mde.EndpointRead):
        names = {f.name for f in dataclasses.fields(cls)}
        assert not names & {"findings", "findings_error", "findings_recorded"}, cls.__name__


def test_the_code_findings_readers_are_scheduled_with_the_scanners() -> None:
    source = (APP / "services/ctem/scheduling/background_passes.py").read_text(encoding="utf-8")
    assert "ctem_code_findings_sync.scheduled_pass" in source
