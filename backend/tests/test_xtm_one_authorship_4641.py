# SPDX-License-Identifier: Apache-2.0

"""#4641: the loop guards of the module listeners (distribution S0 of #4639).

An object XTM One pushed to OpenCTI, OpenAEV or OpenCRQ comes back through the listener and
records nothing; the same object authored by another source records as today.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import inventory_reads
from app.integrations.providers.opencti import systems
from app.services import xtm_one_authorship as authorship
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.sources import evidence_health as health
from app.services.inventory.outbound_opencti import SYSTEM_DESCRIPTION

XTM_REF = {"source_name": "xtm-one", "external_id": "finding-1"}


# --------------------------------------------------------------------------- the helper


@pytest.mark.parametrize(
    ("obj", "destination"),
    [
        ({"external_references": [XTM_REF]}, authorship.OPENCTI),
        ({"externalReferences": {"edges": [{"node": {"source_name": "XTM-One"}}]}}, authorship.OPENCTI),
        ({"labels": ["xtm-one"]}, authorship.OPENCTI),
        ({"objectLabel": [{"value": "xtm-one"}]}, authorship.OPENCTI),
        ({"createdBy": {"name": "XTM One"}}, authorship.OPENCTI),
        ({"description": SYSTEM_DESCRIPTION}, authorship.OPENCTI),
        ({"finding_tags": ["xtm-one"]}, authorship.OPENAEV),
        ({"origin": "xtm_one"}, authorship.OPENAEV),
        ({"asset_external_reference": "xtm-one:asset-1"}, authorship.OPENAEV),
        ({"origin": "XTM_ONE"}, authorship.OPENCRQ),
        ({"tags": [{"name": "xtm-one"}]}, authorship.OPENCRQ),
    ],
)
def test_an_object_xtm_one_wrote_is_authored(obj: dict[str, Any], destination: str) -> None:
    assert authorship.is_xtm_one_authored(obj, destination)


@pytest.mark.parametrize(
    ("obj", "destination"),
    [
        ({"external_references": [{"source_name": "mitre-attack"}]}, authorship.OPENCTI),
        ({"labels": ["xtm"], "createdBy": {"name": "AlienVault"}}, authorship.OPENCTI),
        ({"description": "A server"}, authorship.OPENCTI),
        ({"finding_tags": ["nmap"], "origin": "nuclei"}, authorship.OPENAEV),
        ({"origin": "connector:intune"}, authorship.OPENCRQ),
        ({"external_references": [XTM_REF]}, "aikido"),
        ("not an object", authorship.OPENCTI),
    ],
)
def test_an_object_of_another_source_is_not(obj: Any, destination: str) -> None:
    assert not authorship.is_xtm_one_authored(obj, destination)


def test_the_run_as_user_or_connector_id_marks_authorship() -> None:
    obj = {"created_by": "user-xtm", "origin": "manual"}
    assert authorship.is_xtm_one_authored(obj, authorship.OPENAEV, author_ids=["USER-XTM"])
    assert not authorship.is_xtm_one_authored(obj, authorship.OPENAEV, author_ids=["someone-else"])
    assert not authorship.is_xtm_one_authored(obj, authorship.OPENAEV)


# --------------------------------------------------------------------------- OpenCTI


def _opencti_vulnerability(**extra: Any) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {"type": "vulnerability", "id": "vulnerability--1", "name": "CVE-2026-0001", **extra},
    }


def test_opencti_a_vulnerability_xtm_one_pushed_records_nothing() -> None:
    assert listeners.match("opencti", "create", _opencti_vulnerability()) is not None
    pushed = _opencti_vulnerability(external_references=[XTM_REF])
    assert listeners.match("opencti", "create", pushed) is None
    assert listeners.match("opencti", "create", _opencti_vulnerability(labels=["xtm-one"])) is None


def test_opencti_a_system_xtm_one_pushed_is_never_imported_back() -> None:
    node = {"id": "s-1", "name": "web-01"}
    assert systems.opencti_system(node, "") is not None
    assert systems.opencti_system({**node, "description": SYSTEM_DESCRIPTION}, "") is None
    refs = {"edges": [{"node": {"source_name": "xtm-one"}}]}
    assert systems.opencti_system({**node, "externalReferences": refs}, "") is None
    assert "externalReferences" in systems.opencti_systems_query(False)


# --------------------------------------------------------------------------- OpenAEV


def _openaev_finding(**facts: Any) -> dict[str, Any]:
    meta = {
        "event_type": "finding_created",
        "operation": "CREATE",
        "resource_type": "FINDING",
        "resource_id": "f-1",
        "message": "CVE CVE-2026-0001 on host-1",
        "finding_type": "cve",
        "finding_value": "CVE-2026-0001",
        "finding_assets": ["host-1"],
        **facts,
    }
    return {"_openaev_event": meta}


def test_openaev_a_finding_xtm_one_pushed_records_nothing() -> None:
    assert listeners.match("openaev", "finding_created", _openaev_finding()) is not None
    assert listeners.match("openaev", "finding_created", _openaev_finding(finding_tags=["xtm-one"])) is None
    assert listeners.match("openaev", "finding_created", _openaev_finding(finding_tags=["nmap"])) is not None


def test_openaev_an_asset_xtm_one_pushed_is_never_imported_back() -> None:
    asset = {"asset_id": "a-1", "asset_name": "web-01"}
    assert inventory_reads.openaev_asset(asset) is not None
    assert inventory_reads.openaev_asset({**asset, "asset_tags": ["xtm-one"]}) is None
    assert inventory_reads.openaev_asset({**asset, "asset_external_reference": "xtm-one:asset-9"}) is None


# --------------------------------------------------------------------------- OpenCRQ


def _health(*assets: dict[str, Any]) -> dict[str, Any]:
    return {"markingRefs": [], "assets": list(assets), "sources": []}


def _asset(asset_id: str, sources: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "markingRefs": [],
        "supportingAssetId": asset_id,
        "supportingAssetName": asset_id,
        "state": "expired",
        "lastEvidenceAt": "2026-11-01T00:00:00Z",
        "sources": sources,
        **extra,
    }


def test_opencrq_evidence_only_xtm_one_reports_raises_no_gap() -> None:
    scenario = {"id": "rs-1", "name": "Ransomware"}
    ours = _asset("a-xtm", [{"origin": "xtm_one", "lastSeenAt": "2026-11-01T00:00:00Z"}])
    tagged = _asset("a-tag", [{"origin": "intune"}], origin="xtm-one")
    theirs = _asset("a-intune", [{"origin": "intune", "lastSeenAt": "2026-11-01T00:00:00Z"}])
    mixed = _asset("a-mixed", [{"origin": "xtm_one"}, {"origin": "intune"}])
    gaps = health.gaps_of(scenario, _health(ours, tagged, theirs, mixed))
    assert sorted(g.evidence["opencrq_asset_ids"][0] for g in gaps) == ["a-intune", "a-mixed"]


def test_opencrq_an_asset_with_no_source_keeps_its_gap() -> None:
    gap = _asset("a-none", [], state="no_source")
    assert [g.state for g in health.gaps_of({"id": "rs-1"}, _health(gap))] == ["no_source"]
    assert not authorship.opencrq_sources_all_xtm_one([])
