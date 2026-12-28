"""Two machines of one source named alike are two assets (#5617).

Pure: the import and row plans and ``match_records`` on records in memory, no database.
"""

from __future__ import annotations

import itertools
import uuid
from typing import Any

from app.integrations.providers.openaev import inventory_reads
from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_records as records
from app.services.inventory import platform_import as imp
from app.services.inventory import rows
from app.services.inventory.asset_identity import SourceRecord
from app.services.organization import profile as oc

ORG = uuid.uuid4()


def _row(asset_id: str, name: str) -> Any:
    row = inventory_reads.openaev_asset({"asset_id": asset_id, "asset_name": name})
    assert row is not None
    return row


def _stored(asset_id: str, name: str) -> dict[str, Any]:
    return records.validate_asset(_row(asset_id, name).model_dump(mode="json"))


def _plan(*read_rows: Any, **kwargs: Any) -> imp.ImportPlan:
    args: dict[str, Any] = {"stored": {}, "names": {}, "source_rows": []} | kwargs
    read = imp.ReadResult(rows=list(read_rows), total=len(read_rows))
    return imp.plan_record_import(
        "assets", "openaev", read, validate=records.validate_asset, organization_id=ORG, **args
    )


def test_a_sync_writes_both_same_name_machines_and_skips_nothing() -> None:
    plan = _plan(_row("m-1", "Ada-MacBook-Pro"), _row("m-2", "ada-macbook-pro"))
    assert plan.skipped == [] and plan.new == ["Ada-MacBook-Pro", "ada-macbook-pro"]
    assert [w["external_id"] for w in plan.writes] == ["m-1", "m-2"]


def test_a_new_machine_named_like_a_stored_record_of_the_source_is_written() -> None:
    plan = _plan(
        _row("m-1", "Ada-MacBook-Pro"),
        _row("m-2", "Ada-MacBook-Pro"),
        stored={("openaev", "m-1"): _stored("m-1", "Ada-MacBook-Pro")},
        names={"ada-macbook-pro": "openaev"},
    )
    assert plan.skipped == [] and plan.new == ["Ada-MacBook-Pro"] and plan.unchanged == ["Ada-MacBook-Pro"]
    assert [w["external_id"] for w in plan.writes] == ["m-2"]


def test_the_profile_import_adds_the_second_machine_of_the_source() -> None:
    profile = oc.OrganizationProfile(
        assets_exposure=[oc.AssetEntry(name="ada-macbook-pro", source="openaev", external_id="m-1")]
    )
    plan = imp.plan_import(profile, "assets", "openaev", imp.ReadResult(rows=[_row("m-2", "Ada-MacBook-Pro")], total=1))
    assert plan.new == ["Ada-MacBook-Pro"] and not plan.skipped


def test_an_agent_row_of_a_second_machine_is_added_not_refused() -> None:
    plan = rows.plan_record_upsert(
        "assets",
        "defender",
        [{"name": "Ada-MacBook-Pro", "external_id": "m-2", "category": "host"}],
        validate=records.validate_asset,
        stored={},
        names={"ada-macbook-pro": "defender"},
    )
    assert plan.added == ["Ada-MacBook-Pro"] and not plan.refused


def test_groups_still_keep_one_row_per_name() -> None:
    plan = rows.plan_record_upsert(
        "asset_groups",
        "openaev",
        [{"name": "web", "external_id": "g-2"}],
        validate=records.validate_group,
        stored={},
        names={"web": "openaev"},
    )
    assert plan.refused


def _rec(source: str, ext: str, **ids: str | list[str]) -> SourceRecord:
    return SourceRecord(
        source=source, external_id=ext, identifiers={k: v if isinstance(v, list) else [v] for k, v in ids.items()}
    )


def _fleet() -> list[SourceRecord]:
    return [
        _rec("defender", "m-1", hostname="ada-macbook-pro", device_id="aad-1"),
        _rec("defender", "m-2", hostname="ada-macbook-pro", device_id="aad-2", mac="f8fe5e423382"),
        # A simulation agent on the second laptop: its MAC, the shared name, no device id.
        _rec("openaev", "a-2", hostname="Ada-MacBook-Pro", mac="F8:FE:5E:42:33:82"),
        # A risk record carrying the first laptop's device id.
        _rec("opencrq", "r-1", hostname="ada-macbook-pro", device_id="AAD-1"),
    ]


def test_two_same_name_machines_stay_two_assets_each_with_its_own_records() -> None:
    for perm in itertools.permutations(_fleet()):
        assets = ident.match_records(list(perm))
        groups = sorted(sorted(r.ref.label() for r in a.records) for a in assets)
        assert groups == [["defender:m-1", "opencrq:r-1"], ["defender:m-2", "openaev:a-2"]]


def test_a_shared_mac_never_joins_two_groups_with_different_device_ids() -> None:
    a = _rec("defender", "m-1", device_id="aad-1", mac="f8fe5e423380")
    b = _rec("intune", "i-9", device_id="aad-9", mac="f8fe5e423380")
    first, second = ident.match_records([a, b], key_order=("mac", "device_id", "hostname"))
    assert [(h["kind"], h["with"]) for h in first.possible_matches] == [("mac", second.id)]


def test_a_shared_mac_still_merges_a_record_with_no_device_id() -> None:
    a = _rec("defender", "m-1", device_id="aad-1", mac="f8fe5e423380")
    b = _rec("openaev", "a-1", mac="F8-FE-5E-42-33-80")
    [asset] = ident.match_records([a, b], key_order=("mac", "device_id", "hostname"))
    assert asset.explanation() == "merged on MAC address"
