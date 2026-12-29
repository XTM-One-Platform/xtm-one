# SPDX-License-Identifier: Apache-2.0

"""Findings pushed to OpenCTI through the connector's bundle queue (#4648, part 2): the pure plan and bundle."""

from __future__ import annotations

from typing import Any

from app.services.inventory import outbound_opencti as cti
from app.services.organization import profile as oc
from app.services.xtm_one_authorship import OPENCTI, is_xtm_one_authored

WEB = {"name": "web-01", "category": "host", "criticality": "high"}
DB = {"name": "db-01", "category": "host", "criticality": "low"}
TLP = "marking-definition--f88d31f6-486f-44da-b317-01333bde0b82"
ON = {cti.PUSH_FINDINGS_FILTER: True, cti.MARKINGS_FILTER: [TLP, "not-a-marking"]}


def _profile(*assets: dict[str, Any]) -> oc.OrganizationProfile:
    return oc.parse_profile({"name": "Acme", "assets_exposure": list(assets)})


def _finding(asset: str, cve: str, **extra: Any) -> dict[str, Any]:
    return {
        "asset_key": asset,
        "finding_key": cve,
        "identity_keys": [],
        "state": "open",
        "kind": "vulnerability",
        "title": f"{cve} on {asset}",
        "source_provider": "tenable",
        "source_link": "https://cloud.tenable.com/finding/1",
        **extra,
    }


def _plan(
    findings: list[dict[str, Any]],
    ids: dict[str, str] | None = None,
    current: Any = None,
    filters: Any = ON,
    *,
    partial: bool = False,
) -> tuple[Any, dict[str, str]]:
    ids = dict(ids or {})
    current = current or {}
    profile = _profile(WEB, DB)
    plan = cti.plan_opencti_outbound(profile, {}, current, ids, filters)
    selected = cti.selected_asset_names(profile, filters)
    return cti.plan_opencti_findings(plan, findings, selected, current, ids, filters, partial=partial), ids


def test_findings_are_off_unless_the_sync_turns_them_on() -> None:
    plan, _ = _plan([_finding("web-01", "CVE-2024-1234")], filters={})
    assert plan.findings == [] and plan.findings_delete == []
    assert not cti.pushes_findings({cti.PUSH_FINDINGS_FILTER: "yes"})


def test_an_open_cve_of_a_pushed_system_is_planned_once() -> None:
    findings = [
        _finding("web-01", "cve-2024-1234"),
        _finding("WEB-01", "CVE-2024-1234"),  # same asset, same CVE: one ``has``
        _finding("web-01", "check:19506"),  # not a CVE: never a Vulnerability, a Note (#5062)
        _finding("web-01", "CVE-2024-9999", state="fixed"),
        _finding("web-01", "CVE-2024-8888", kind="secret"),
        _finding("unknown-host", "CVE-2024-1234"),  # not a pushed System
    ]
    plan, _ = _plan(findings)
    assert [(k, s) for k, s, _ in plan.findings] == [
        ("finding:web-01|CVE-2024-1234", "system:web-01"),
        ("finding-note:web-01|check:19506", "system:web-01"),
    ]
    assert plan.markings == [TLP]
    assert plan.summary()["findings_create"] == ["finding:web-01|CVE-2024-1234", "finding-note:web-01|check:19506"]
    assert plan.findings_skipped == {"asset_not_pushed": 1, "kind_not_supported": 1}


def test_a_finding_matched_by_an_identity_key_lands_on_its_system() -> None:
    plan, _ = _plan([_finding("10.0.0.5", "CVE-2024-1234", identity_keys=["db-01"])])
    assert [s for _, s, _ in plan.findings] == ["system:db-01"]


def test_the_bundle_carries_vulnerability_has_author_marking_and_reference() -> None:
    plan, ids = _plan([_finding("web-01", "CVE-2024-1234")])
    upserts, deletions, _ = cti.build_bundle_objects(plan, ids, {})
    assert deletions == []
    by_type: dict[str, list[dict[str, Any]]] = {}
    for obj in upserts:
        by_type.setdefault(obj["type"], []).append(obj)
    vuln = by_type["vulnerability"][0]
    assert vuln["id"] == cti.vulnerability_stix_id("CVE-2024-1234")
    assert vuln["name"] == "CVE-2024-1234" and vuln["object_marking_refs"] == [TLP]
    has = next(o for o in by_type["relationship"] if o["relationship_type"] == "has")
    system_id = cti.system_stix_id("web-01")
    assert has["source_ref"] == system_id and has["target_ref"] == vuln["id"]
    assert has["id"] == cti.relationship_stix_id("has", system_id, vuln["id"])
    assert has["created_by_ref"] == cti.author_stix_id() == vuln["created_by_ref"]
    assert has["external_references"] == [
        {
            "source_name": "xtm-one",
            "external_id": "CVE-2024-1234",
            "description": "Found by tenable",
            "url": "https://cloud.tenable.com/finding/1",
        }
    ]
    author = next(o for o in by_type["identity"] if o["id"] == cti.author_stix_id())
    assert author["name"] == "XTM One" and author["identity_class"] == "organization"
    assert ids["finding:web-01|CVE-2024-1234"] == has["id"]


def test_what_xtm_one_pushes_is_never_read_back_as_a_signal() -> None:
    plan, ids = _plan([_finding("web-01", "CVE-2024-1234")])
    upserts, _, _ = cti.build_bundle_objects(plan, ids, {})
    has = next(o for o in upserts if o.get("relationship_type") == "has")
    vuln = next(o for o in upserts if o["type"] == "vulnerability")
    assert is_xtm_one_authored(has, OPENCTI)
    # The Vulnerability carries no xtm-one reference (it is shared): its author is the mark.
    assert is_xtm_one_authored(vuln, OPENCTI)
    # As a stream event's ``data`` holds it, with no caller-given author ids.
    assert is_xtm_one_authored(
        {"type": "vulnerability", "name": "CVE-2024-1234", "created_by_ref": vuln["created_by_ref"]}, OPENCTI
    )


def test_a_vulnerability_of_another_author_is_still_read() -> None:
    other = "identity--0f2a7e33-1b77-5a39-9c1c-1f1d0f6d5a10"
    assert not is_xtm_one_authored({"type": "vulnerability", "name": "CVE-2024-1234", "created_by_ref": other}, OPENCTI)
    assert not is_xtm_one_authored({"type": "vulnerability", "name": "CVE-2024-1234"}, OPENCTI)


def test_the_vulnerability_id_is_the_one_opencti_derives_from_the_name() -> None:
    assert cti.vulnerability_stix_id("CVE-2024-1234") == cti.vulnerability_stix_id(" cve-2024-1234 ")
    assert cti.vulnerability_stix_id("CVE-2024-1234").startswith("vulnerability--")


def test_a_fixed_finding_withdraws_only_its_has_through_a_delete_operation() -> None:
    has_id = "relationship--11111111-1111-5111-8111-111111111111"
    ids = {"finding:web-01|CVE-2024-1234": has_id}
    current = {has_id: {"id": "x", "standard_id": has_id, "fromId": "s", "toId": "v"}}
    plan, ids = _plan([_finding("web-01", "CVE-2024-1234", state="fixed")], ids, current)
    assert plan.findings == [] and plan.findings_delete == [("finding:web-01|CVE-2024-1234", has_id)]
    _, deletions, forget = cti.build_bundle_objects(plan, ids, current)
    assert [d["id"] for d in deletions] == [has_id]
    assert deletions[0]["extensions"][cti.OPENCTI_EXTENSION]["opencti_operation"] == "delete"
    assert (deletions[0]["relationship_type"], deletions[0]["source_ref"], deletions[0]["target_ref"]) == (
        "has",
        "s",
        "v",
    )
    assert forget[has_id] == ["finding:web-01|CVE-2024-1234"]


def test_turning_the_push_off_withdraws_what_it_pushed() -> None:
    has_id = "relationship--22222222-2222-5222-8222-222222222222"
    ids = {"finding:web-01|CVE-2024-1234": has_id}
    plan, _ = _plan([_finding("web-01", "CVE-2024-1234")], ids, {has_id: {"id": has_id}}, filters={})
    assert plan.findings_delete == [("finding:web-01|CVE-2024-1234", has_id)]


def test_a_pushed_finding_still_open_is_idempotent() -> None:
    has_id = "relationship--33333333-3333-5333-8333-333333333333"
    ids = {"finding:web-01|CVE-2024-1234": has_id}
    plan, _ = _plan([_finding("web-01", "CVE-2024-1234")], ids, {has_id: {"id": has_id}})
    assert plan.findings == [] and plan.findings_delete == []


def test_a_deleted_system_takes_its_has_with_it() -> None:
    system_id = cti.system_stix_id("old-01")
    has_id = "relationship--44444444-4444-5444-8444-444444444444"
    ids = {"system:old-01": system_id, "finding:old-01|CVE-2024-1234": has_id}
    current = {system_id: {"id": system_id, "name": "old-01"}, has_id: {"id": has_id}}
    plan, ids = _plan([], ids, current)
    assert plan.findings_delete == []  # not deleted one by one
    _, deletions, forget = cti.build_bundle_objects(plan, ids, current)
    assert [d["id"] for d in deletions] == [system_id]
    assert sorted(forget[system_id]) == ["finding:old-01|CVE-2024-1234", "system:old-01"]


def test_a_cut_read_withdraws_nothing_5533() -> None:
    """A read the time budget cut saw only part of the open findings: a ``has`` it did not see stays."""
    has_id = "relationship--55555555-5555-5555-8555-555555555555"
    ids = {"finding:web-01|CVE-2024-1111": has_id}
    current = {has_id: {"id": has_id}}
    read = [_finding("web-01", f"CVE-2024-{n:05d}") for n in range(10000, 10050)]
    plan, _ = _plan(read, ids, current, partial=True)
    assert plan.findings_partial is True
    assert plan.findings_delete == []  # CVE-2024-1111 was not read, not fixed
    assert len(plan.findings) == len(read)  # what was read is still pushed
    assert plan.summary()["findings_partial"] is True
    # The same read complete withdraws the unseen one.
    plan, _ = _plan(read, ids, current)
    assert plan.findings_delete == [("finding:web-01|CVE-2024-1111", has_id)]


def test_a_partial_read_keeps_the_pushed_systems_has_even_with_the_push_off_4944() -> None:
    has_id = "relationship--66666666-6666-5666-8666-666666666666"
    ids = {"finding:web-01|CVE-2024-1234": has_id}
    plan, _ = _plan([], ids, {has_id: {"id": has_id}}, partial=True)
    assert plan.findings_delete == []


def test_matched_tells_nothing_new_from_nothing_found_4944() -> None:
    has_id = "relationship--77777777-7777-5777-8777-777777777777"
    ids = {"finding:web-01|CVE-2024-1234": has_id}
    plan, _ = _plan([_finding("web-01", "CVE-2024-1234")], ids, {has_id: {"id": has_id}})
    assert plan.findings == [] and plan.findings_matched == 1  # nothing new
    plan, _ = _plan([])
    assert plan.findings == [] and plan.findings_matched == 0  # nothing found


def test_the_markings_are_on_every_pushed_object_4944() -> None:
    profile = _profile(WEB)
    installed = {"web-01": [{"vendor": "nginx", "product": "nginx", "version": "1.25.0"}]}
    plan = cti.plan_opencti_outbound(profile, installed, {}, {}, ON)
    plan = cti.plan_opencti_findings(plan, [_finding("web-01", "CVE-2024-1234")], {"web-01": "web-01"}, {}, {}, ON)
    upserts, _, _ = cti.build_bundle_objects(plan, {}, {})
    pushed = [o for o in upserts if o["id"] != cti.author_stix_id()]
    assert {o["type"] for o in pushed} >= {"identity", "vulnerability", "relationship"}
    assert all(o.get("object_marking_refs") == [TLP] for o in pushed)
    # Without markings set, none is written.
    plan = cti.plan_opencti_outbound(profile, installed, {}, {}, {cti.PUSH_FINDINGS_FILTER: True})
    upserts, _, _ = cti.build_bundle_objects(plan, {}, {})
    assert all("object_marking_refs" not in o for o in upserts)


def test_the_read_filter_takes_the_destination_filters_4944() -> None:
    flt = cti.finding_filter(
        {"finding_severities": ["critical"], "finding_kev": True, "finding_min_cvss": 9, "finding_kinds": ["code_flaw"]}
    )
    # #5062: the card's kinds are read as chosen; what OpenCTI cannot receive is a counted skip.
    assert flt.kinds == ("code_flaw",) and flt.states == ("open",)
    assert flt.severities == ("critical",) and flt.kev is True and flt.min_cvss == 9.0
    assert flt.stable_assets_only is False
    assert cti.finding_filter({}).kev is None and cti.finding_filter({}).min_cvss is None


def test_markings_keep_only_marking_definition_ids() -> None:
    assert cti.finding_markings({cti.MARKINGS_FILTER: TLP}) == [TLP]
    assert cti.finding_markings({cti.MARKINGS_FILTER: [TLP, TLP, "", 3]}) == [TLP]
    assert cti.finding_markings(None) == []
