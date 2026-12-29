# SPDX-License-Identifier: Apache-2.0

"""#3949: a new_vulnerability case takes its product from the CVE evidence and never proves exposure by name.

One low-confidence OpenCTI ``has`` relation (an unrelated Software, no inventory row) recorded a
``new_vulnerability`` signal whose case was labelled on that Software while the CVE's references
resolved ``Node.js`` in inventory; 114 of 115 hops matched ``Python`` or ``hyper`` inside
``python-hyper brotlicffi`` by name, none version-verified, and KEV still counted as proof because a
typed product resolved elsewhere. Each cause is pinned here.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import case_cves, product_labels
from app.services.ctem.scoping import scope_gate as gate

TODAY = date(2026, 12, 5)
CVE = "CVE-2025-66666"
OUTLIER = "Acme Archive Viewer"
NODE_REFS = [f"cpe:2.3:a:nodejs:node.js:{v}:*:*:*:*:*:*:*" for v in ("22.1.0", "22.2.0", "24.0.0", "24.1.0")]
HYPER_REF = "python-hyper brotlicffi 1.1.0.0"


def _signal(products: list[str], *, cve_software: list[str] | None = None, software: str = OUTLIER) -> CtemSignal:
    reconcile: dict[str, Any] = {"products": products, "cve_software": cve_software or [*NODE_REFS, HYPER_REF]}
    return cast(
        "CtemSignal",
        SimpleNamespace(
            id=uuid.uuid4(),
            trigger_path="new_vulnerability",
            subject_kind="vulnerability",
            subject_ref=CVE,
            subject_label=CVE,
            evidence={"cve": CVE, "kev": True, "software": [software]},
            decision={"outcome": "case", "reconcile": reconcile},
        ),
    )


def test_the_outlier_relation_never_labels_the_case() -> None:
    assert product_labels.product_label(_signal(["Node.js"])) == "Node.js"


def test_the_product_most_cve_references_name_wins() -> None:
    assert case_cves.cve_evidence_product(_signal(["zip", "Node.js"])) == "Node.js"


def test_the_reported_software_keeps_the_label_when_it_resolved_in_inventory() -> None:
    assert product_labels.product_label(_signal(["Node.js", OUTLIER])) == OUTLIER


def test_no_resolved_product_falls_back_to_the_reported_software() -> None:
    assert product_labels.product_label(_signal([])) == OUTLIER


def test_another_path_keeps_the_reported_software() -> None:
    signal = _signal(["Node.js"])
    signal.trigger_path = "relevant_threat"
    assert product_labels.product_label(signal) == OUTLIER


def test_a_joining_signal_relabels_a_case_whose_fix_map_names_another_product() -> None:
    case = CtemCase(product_label=OUTLIER, fixed_versions={"Node.js": "24.22.1"})
    assert product_labels.replaces_label(case, "Node.js") is True
    agreed = CtemCase(product_label="Node.js", fixed_versions={"Node.js": "24.22.1"})
    assert product_labels.replaces_label(agreed, "Node.js") is False
    named = CtemCase(product_label=OUTLIER, fixed_versions={OUTLIER: "2.0"})
    assert product_labels.replaces_label(named, "Node.js") is False


def test_name_only_hops_are_not_case_assets_on_a_vulnerability_path() -> None:
    decision = {
        "inputs": {"trigger_path": "new_vulnerability"},
        "reconcile": {
            "assets": [],
            "primary_assets": [
                {"asset": "MAC-01", "reference": HYPER_REF, "match": "name", "version_verified": False},
                {"asset": "org/hyper-tools", "reference": HYPER_REF, "match": "name", "version_verified": False},
                {"asset": "WIN-01", "reference": NODE_REFS[0], "match": "cpe", "version_verified": True},
            ],
        },
    }
    assert pa.decision_assets(decision) == ["WIN-01"]


# ── the gate: name-only links are never proven by KEV ─────────────────────


@pytest.fixture
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _hop(asset: str) -> dict[str, Any]:
    return {"asset": asset, "software": "Python", "reference": HYPER_REF, "match": "name", "version_verified": False}


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"software": [OUTLIER], "cve": CVE, "kev": True},
        cve_kev=True,
    )


def test_name_only_links_are_unverified_even_with_a_typed_product_elsewhere() -> None:
    resolution = gate.Resolution(products=["Node.js"], primary_assets=[_hop("MAC-01"), _hop("MAC-02")])
    assert gate.name_only_links(resolution) is True
    assert gate.version_unverified_reach(_facts(), resolution) is True


def test_one_verified_hop_keeps_the_reach_proven() -> None:
    verified = {"asset": "WIN-01", "reference": NODE_REFS[0], "match": "cpe", "version_verified": True}
    resolution = gate.Resolution(products=["Node.js"], primary_assets=[_hop("MAC-01"), verified])
    assert gate.name_only_links(resolution) is False


def test_an_evidence_named_asset_keeps_the_reach() -> None:
    resolution = gate.Resolution(
        products=["Node.js"], primary_assets=[_hop("MAC-01")], scope=gate.EVIDENCE_ASSETS_SCOPE
    )
    assert gate.name_only_links(resolution) is False


def test_kev_is_no_proof_for_name_only_links(_no_platform: None) -> None:
    resolution = gate.Resolution(products=["Node.js"], primary_assets=[_hop("MAC-01")])
    unproven = gate.version_unverified_reach(_facts(), resolution)
    confidence, _lenses, proven = gate._confidence(_facts(), [], name_only=unproven)
    assert proven is False
    assert confidence != "high"
