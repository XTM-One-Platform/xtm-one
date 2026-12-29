# SPDX-License-Identifier: Apache-2.0

"""#2832: the OpenCRQ link sync places supporting assets the inventory knows under another key."""

import uuid
from datetime import date
from typing import Any

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.inventory.connectors import opencrq_links as links
from app.services.organization import profile as oc

PRIMARY_ASSETS = {"pa-1": "Licensing"}


def _link(link_id: str, supporting: str, name: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "id": link_id,
        "primaryAssetId": "pa-1",
        "supportingAssetId": supporting,
        "supportingAssetName": name,
        "roles": ["processes"],
        **extra,
    }


def test_a_record_of_another_source_carrying_the_opencrq_id_is_linked() -> None:
    record = uuid.uuid4()
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "renamed in OpenCRQ")],
        {},
        {},
        [],
        records_by_external_id={"sa-1": [record]},
    )
    assert [w.record_id for w in plan.add] == [record]
    assert not plan.unplaced


def test_the_derived_name_is_tried_when_the_name_is_empty() -> None:
    record = uuid.uuid4()
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "", supportingAssetDerivedName="lic-api-01")],
        {},
        {"lic-api-01": [record]},
        [],
    )
    assert [w.record_id for w in plan.add] == [record]


def test_an_identity_hostname_key_places_a_device_named_otherwise() -> None:
    record = uuid.uuid4()
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "LIC API 01")],
        {},
        {},
        [],
        records_by_identity={"hostname:lic-api-01": [record]},
    )
    assert [w.record_id for w in plan.add] == [record]


def test_an_identity_fqdn_key_places_a_service_named_by_its_fqdn() -> None:
    record = uuid.uuid4()
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "LIC-API-01.corp.example.com")],
        {},
        {},
        [],
        records_by_identity={"fqdn:lic-api-01.corp.example.com": [record]},
    )
    assert [w.record_id for w in plan.add] == [record]


def test_an_fqdn_name_gives_no_hostname_key_2837() -> None:
    """#2837: the first label of an FQDN is never a hostname key; a bare name still is."""
    assert links.identity_keys(["app.a.example.com"]) == ["fqdn:app.a.example.com"]
    assert links.identity_keys(["https://app.a.example.com/x"]) == ["fqdn:app.a.example.com"]
    assert links.identity_keys(["app"]) == ["hostname:app"]


def test_an_fqdn_never_matches_the_same_short_host_of_another_domain_2837() -> None:
    """#2837: ``app.a.example.com`` is not the inventory asset ``app`` whose FQDN is ``app.b.example.com``."""
    record = uuid.uuid4()
    identity = {"hostname:app": [record], "fqdn:app.b.example.com": [record]}
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "app.a.example.com")],
        {},
        {},
        [],
        records_by_identity=identity,
    )
    assert not plan.add
    assert plan.summary()["unplaced_by_reason"] == {"no_inventory_record": 1}


def test_a_bare_name_still_matches_the_inventory_hostname_2837() -> None:
    record = uuid.uuid4()
    identity = {"hostname:app": [record], "fqdn:app.b.example.com": [record]}
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "app")],
        {},
        {},
        [],
        records_by_identity=identity,
    )
    assert [w.record_id for w in plan.add] == [record]


def test_detail_keys_read_from_opencrq_place_the_link() -> None:
    record = uuid.uuid4()
    keys = links.detail_keys(
        {"name": "Licensing API", "url": "https://license.example.com/api", "properties": {"hostname": "lic-api-01"}}
    )
    assert "license.example.com" in keys and "lic-api-01" in keys
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "Licensing API")],
        {},
        {"license.example.com": [record]},
        [],
        extra_keys={"sa-1": keys},
    )
    assert [w.record_id for w in plan.add] == [record]


def test_an_unplaced_link_says_why_and_what_was_tried() -> None:
    plan = links.plan_links(PRIMARY_ASSETS, [_link("l1", "sa-9", "nowhere")], {}, {}, [])
    summary = plan.summary()
    assert summary["not_in_inventory_count"] == 1
    assert summary["unplaced_by_reason"] == {"no_inventory_record": 1}
    entry = summary["unplaced"][0]
    assert entry["opencrq_id"] == "sa-9" and entry["reason"] == "no_inventory_record"
    assert entry["tried"][:2] == ["opencrq_id", "external_id"] and entry["hint"]


def test_two_assets_under_one_identity_key_stay_ambiguous() -> None:
    plan = links.plan_links(
        PRIMARY_ASSETS,
        [_link("l1", "sa-1", "lic-api-01")],
        {},
        {},
        [],
        records_by_identity={"hostname:lic-api-01": [uuid.uuid4(), uuid.uuid4()]},
    )
    assert not plan.add
    assert plan.summary()["unplaced_by_reason"] == {"several_assets": 1}


def test_a_drift_signal_on_a_linked_asset_carries_the_primary_asset_criticality() -> None:
    """The chain end to end: a placed link reaches the primary asset, whose criticality the scope records."""
    profile = oc.parse_profile(
        {
            "primary_assets": [
                {"name": "Licensing", "criticality": "critical", "source": "opencrq", "external_id": "pa-1"}
            ],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )
    reacher = pa.Reacher(name="lic-api-01", keys={"lic-api-01"})
    reacher.links.append((pa.Link("licensing", "opencrq", ("processes",)), "asset", "lic-api-01"))
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])
    facts = gate.SignalFacts(
        trigger_path="surface_drift",
        lens="exposure",
        subject_kind="asset",
        subject_ref="lic-api-01",
        source_provider="openaev",
        evidence={"asset": "lic-api-01"},
    )
    decision = gate.decide(profile, facts, primary_assets=index, today=date(2026, 11, 28))
    assert decision.record["scope"]["criticality"] == "critical"
    assert decision.record["reason_code"] != "primary_asset_below_policy"
