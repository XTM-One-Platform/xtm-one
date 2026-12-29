# SPDX-License-Identifier: Apache-2.0

"""#6301: a software ``has`` relationship to a CVE is decided on the software it starts from alone.

A vendor that lists one OpenCTI Software per hardware SKU relates each SKU to the CVE. Such a
relationship whose product is not in the inventory was decided in scope through Windows, because the
gate added every software OpenCTI relates to the whole CVE (#2171). The relationship's own software
is the only product it speaks for: un-inventoried, it resolves to nothing; inventoried, it reaches
through that product only. A signal naming no software (a Vulnerability, a threat) still reads the
CVE's software.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 12, 20)
CVE = "CVE-2026-145705"
WINDOWS = "Windows 11"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "software": [{"product": WINDOWS}, {"product": "Siemens Simatic IPC Manager"}],
            "assets_exposure": [
                {"name": "lapt-0001", "internet_facing": "no", "products": [WINDOWS]},
                {"name": "ipc-0001", "internet_facing": "no", "products": ["Siemens Simatic IPC Manager"]},
            ],
        }
    )


def _has(software: str, **kw) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=CVE,
        source_provider="opencti",
        evidence={"stix_type": "relationship:has", "cve": CVE, "kev": True, "software": [software]},
        **kw,
    )


def _cve_software() -> tuple[str, ...]:
    # What OpenCTI relates to the whole CVE: Windows builds and the vendor's other SKUs.
    return (WINDOWS, "Windows 10", "siemens simatic_ipc347e_firmware", "mongoid")


def test_an_uninventoried_sku_never_reaches_through_the_cves_other_software():
    facts = _has("siemens simatic_ipc_bx-53a", cve_software=_cve_software(), cve_lookup="read")
    decision = gate.decide(_profile(), facts, today=TODAY)
    reconcile = decision.record["reconcile"]
    assert decision.record["reason_code"] == "subject_unresolved"
    assert reconcile["products"] == []
    assert reconcile["software_refs"] == ["siemens simatic_ipc_bx-53a"]
    assert decision.outcome != "case"


def test_an_inventoried_product_reaches_through_that_product_only():
    facts = _has(WINDOWS, cve_software=_cve_software(), cve_lookup="read")
    decision = gate.decide(_profile(), facts, today=TODAY)
    reconcile = decision.record["reconcile"]
    assert reconcile["products"] == [WINDOWS]
    assert reconcile["software_refs"] == [WINDOWS]
    assert "lapt-0001" in reconcile["assets"] and "ipc-0001" not in reconcile["assets"]


def test_a_relationship_naming_its_software_takes_no_cve_software_read():
    facts = _has("siemens simatic_ipc_bx-53a")
    assert gate.relationship_software(facts) == ["siemens simatic_ipc_bx-53a"]
    assert gate.cve_software_cves(facts) == []
    decision = gate.decide(_profile(), facts, today=TODAY)
    # Not applicable, so the decision is settled, never held incomplete waiting for a read it never takes.
    assert decision.record["reconcile"]["cve_lookup"] == gate.LOOKUP_NOT_APPLICABLE
    assert decision.record["incomplete"] is False


def test_a_signal_naming_no_software_still_reads_the_cve_software():
    vulnerability = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=CVE,
        source_provider="opencti",
        evidence={"stix_type": "vulnerability", "cve": CVE},
    )
    assert gate.relationship_software(vulnerability) == []
    assert gate.cve_software_cves(vulnerability) == [CVE]
    # A relationship from the placeholder Software (#4514) names no product: the CVE's software is read.
    placeholder = _has("n/a n/a (n/a)")
    assert gate.relationship_software(placeholder) == []
    assert gate.cve_software_cves(placeholder) == [CVE]


@pytest.mark.asyncio
async def test_the_store_never_reads_the_cve_software_for_a_relationship_naming_its_software(monkeypatch):
    seen: list[tuple] = []

    async def fake_cve_software(db, reader, cves, *, release=False):
        seen.append((reader, tuple(cves)))
        return _cve_software(), "read"

    async def no_fallback(db):
        return None

    monkeypatch.setattr(ctem_cve_software, "cve_software", fake_cve_software)
    monkeypatch.setattr(store, "default_scenario_reader", no_fallback)

    class _Nested:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    db = SimpleNamespace(info={}, begin_nested=lambda: _Nested())
    row = SimpleNamespace(id="s1", recorded_by=str(uuid.uuid4()))
    facts = _has("siemens simatic_ipc_bx-53a")
    assert await store._with_cve_software(db, row, facts, _profile(), None) is facts
    assert seen == []
