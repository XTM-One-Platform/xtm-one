"""A side finding keeps its CVE (#5572, S1).

The seeded loop wrote the CVE of a device side finding in prose only, ``parse`` turned the text into
``{"summary": ...}`` and the signal named no CVE, so the loop keyed the device on its own
``patch:asset/<device>`` case: one fix ended in one case and one decision card per device. Now the
write's ``cves`` (or the CVE ids of the evidence text) land in ``evidence.cves``, and a device finding
of a vulnerability path written on a CVE case inherits that case's CVEs.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import fix_resolution

DEVICE = {
    "subject": "lapt-0042",
    "subject_kind": "asset",
    "trigger_path": "new_vulnerability",
    "source": "defender",
}


def _signal(finding: side.SideFinding, case_id: uuid.UUID | None = None) -> Any:
    clean = side.signal_input(finding, case_id=case_id)
    return SimpleNamespace(
        trigger_path=clean.trigger_path,
        source_provider=clean.source_provider,
        subject_kind=clean.subject_kind,
        subject_ref=clean.subject_ref,
        subject_label=None,
        source_external_id=None,
        evidence=clean.evidence,
    )


def test_the_cve_written_in_prose_only_is_structured() -> None:
    (finding,) = side.parse([{**DEVICE, "evidence": "Same end-of-life runtime as cve-2023-38180 on this laptop"}])
    assert finding.evidence["cves"] == ["CVE-2023-38180"]
    assert finding.evidence["summary"].startswith("Same end-of-life runtime")
    assert case_keys.signal_cves(_signal(finding)) == ["CVE-2023-38180"]


def test_the_structured_cves_and_fix_are_kept() -> None:
    raw = {**DEVICE, "cves": ["CVE-2023-38180", "CVE-2023-36799"], "fixed_version": "8.0.11", "evidence": {}}
    (finding,) = side.parse([raw])
    assert finding.evidence["cves"] == ["CVE-2023-38180", "CVE-2023-36799"]
    assert finding.evidence["fixed_version"] == "8.0.11"


def test_a_cve_key_already_in_the_evidence_wins_over_the_text() -> None:
    raw = {**DEVICE, "evidence": {"cve": "CVE-2024-0001", "summary": "also mentions CVE-2024-0002"}}
    (finding,) = side.parse([raw])
    assert "cves" not in finding.evidence
    assert case_keys.signal_cves(_signal(finding)) == ["CVE-2024-0001"]


def test_a_finding_with_no_cve_is_unchanged() -> None:
    raw = {"subject": "203.0.113.7", "subject_kind": "asset", "trigger_path": "new_exposure", "evidence": "port 22"}
    (finding,) = side.parse([raw])
    assert finding.evidence == {"summary": "port 22"}


def test_a_device_found_on_a_cve_case_inherits_its_cve() -> None:
    case = SimpleNamespace(id=uuid.uuid4(), keys=["patch:vulnerability/cve-2023-38180"])
    (finding,) = side.parse([{**DEVICE, "evidence": "same runtime"}])
    kept = side.inherited(finding, case)
    assert kept.evidence["cves"] == ["CVE-2023-38180"]
    assert case_keys.signal_cves(_signal(kept, case.id)) == ["CVE-2023-38180"]
    # The device joins the CVE's case instead of its own patch:asset/<device> case.
    assert fix_resolution.fix_of(_signal(kept, case.id)).key == "patch:vulnerability/cve-2023-38180"
    assert fix_resolution.fix_of(_signal(finding)).key.startswith("patch:asset/")


def test_inheritance_needs_the_same_exposure() -> None:
    case = SimpleNamespace(id=uuid.uuid4(), keys=["patch:vulnerability/cve-2023-38180"])
    identity = side.parse(
        [{"subject": "j.doe@example.com", "subject_kind": "identity", "trigger_path": "credential_leak"}]
    )[0]
    assert side.inherited(identity, case) is identity
    (own,) = side.parse([{**DEVICE, "cves": "CVE-2024-1111"}])
    assert side.inherited(own, case).evidence["cves"] == ["CVE-2024-1111"]
    asset_case = SimpleNamespace(id=uuid.uuid4(), keys=["patch:asset/lapt-0001"])
    (bare,) = side.parse([DEVICE])
    assert side.inherited(bare, asset_case) is bare


def test_an_evidence_that_is_not_an_object_or_a_text_is_refused() -> None:
    import pytest

    with pytest.raises(side.SideFindingError, match="evidence"):
        side.parse([{**DEVICE, "evidence": 12}])
