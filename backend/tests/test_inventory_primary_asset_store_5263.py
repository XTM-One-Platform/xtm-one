# SPDX-License-Identifier: Apache-2.0

"""#5263 S2: the profile's primary assets are read from and written to the entity store."""

import importlib.util
import uuid
from pathlib import Path
from typing import Any

from app.services.inventory import primary_asset_store as store
from app.services.inventory.primary_assets import SourceRecord
from app.services.organization import profile as oc

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "p5263pasrc01_primary_assets_multi_source.py"
)


def _asset(name: str, *records: SourceRecord, position: int = 1) -> store.StoredAsset:
    return store.StoredAsset(id=uuid.uuid4(), name=name, records=list(records), position=position)


def _ocrq(name: str, external_id: str, **fields: Any) -> SourceRecord:
    return SourceRecord(source="opencrq", external_id=external_id, name=name, fields=fields, sync_id="s1")


def _typed(name: str, **fields: Any) -> SourceRecord:
    return SourceRecord(source="manual", external_id="", name=name, fields=fields)


def test_a_merged_primary_asset_is_served_with_its_sources_and_its_hand_record_provenance():
    asset = _asset("Payments", _ocrq("payments", "x1", owner="Finance"), _typed("Payments", criticality="critical"))
    row = store.served_row(asset)
    assert row["sources"] == ["opencrq", "manual"]
    assert (row["source"], row["external_id"]) == ("manual", "")
    # The OpenCRQ id is kept on the merged row although the typed record leads its provenance.
    assert row["external_ids"] == {"opencrq": "x1"}
    served = oc.PrimaryAsset.model_validate(row)
    assert served.id_in("opencrq") == "x1" and served.known_ids == ["x1"]
    assert served.id_in("manual") == ""
    assert (row["criticality"], row["owner"]) == ("critical", "Finance")
    # The served row is a valid profile row, its sources kept.
    assert oc.PrimaryAsset.model_validate(row).sources == ["opencrq", "manual"]


def test_saving_the_served_rows_back_writes_nothing():
    stored = [
        _asset("Payments", _ocrq("Payments", "x1", criticality="high"), _typed("Payments", owner="CISO")),
        _asset("Mail", _ocrq("Mail", "x2"), position=2),
    ]
    rows = [store.served_row(a) for a in stored]
    assert store.plan_write(stored, rows).is_noop


def test_an_edited_merged_row_changes_its_hand_record_never_the_module_record():
    module = _ocrq("Payments", "x1", criticality="medium", owner="Finance")
    stored = [_asset("Payments", module, _typed("Payments", criticality="critical"))]
    row = {**store.served_row(stored[0]), "owner": "CISO"}
    plan = store.plan_write(stored, [row])
    assert plan.changed == {0}
    records = plan.assets[0].records
    assert records[0] is module
    assert (records[1].source, records[1].fields["owner"]) == ("manual", "CISO")


def test_a_new_name_is_a_new_primary_asset_and_a_name_left_out_is_deleted():
    kept = _asset("Payments", _typed("Payments"))
    gone = _asset("Legacy", _typed("Legacy"), position=2)
    plan = store.plan_write([kept, gone], [store.served_row(kept), {"name": "CRM"}], {})
    assert plan.delete == [gone.id]
    assert [a.name for a in plan.assets] == ["Payments", "CRM"]
    assert plan.assets[1].id is None and plan.changed == {1}


def test_one_name_gone_and_one_new_with_nothing_else_different_is_a_rename_when_the_save_says_nothing() -> None:
    kept, gone = _asset("Mail", _typed("Mail")), _asset("Payroll", _typed("Payroll", owner="CFO"), position=2)
    plan = store.plan_write([kept, gone], [store.served_row(kept), {"name": "Payroll EU", "owner": "CFO"}])
    assert plan.delete == [] and [a.id for a in plan.assets] == [kept.id, gone.id]
    assert plan.assets[1].name == "Payroll EU"


def test_a_row_with_another_id_or_another_source_is_never_taken_for_a_rename() -> None:
    for row in ({"source": "opencrq", "external_id": "x9"}, {"source": "csv"}, {"external_id": "p9"}):
        gone = _asset("Payroll", _typed("Payroll"))
        assert store.plan_write([gone], [{"name": "Payroll EU", **row}]).delete == [gone.id]
    synced = _asset("Payroll", _ocrq("Payroll", "x1"))
    assert store.plan_write([synced], [{"name": "Payroll EU"}]).delete == [synced.id]


def test_a_rename_that_names_nothing_stored_or_a_row_saved_twice_is_ignored() -> None:
    a, b = _asset("A", _typed("A")), _asset("B", _typed("B"), position=2)
    unknown = store.plan_write([a, b], [store.served_row(a), store.served_row(b)], {"A": "Nothing", "C": "B"})
    assert unknown.is_noop
    twice = store.plan_write([a, b], [{"name": "B", "owner": "x"}, store.served_row(b)], {"B": "A"})
    assert twice.delete == [a.id] and [x.id for x in twice.assets] == [b.id]


def test_a_row_whose_own_id_names_another_primary_asset_keeps_that_one_whatever_the_rename_says() -> None:
    a = _asset("A", _typed("A"))
    b = _asset("B", SourceRecord(source="manual", external_id="p1", name="B"), position=2)
    plan = store.plan_write([a, b], [{"name": "C", "external_id": "p1"}], {"C": "A"})
    assert plan.delete == [a.id] and [(x.id, x.name) for x in plan.assets] == [(b.id, "C")]


def test_a_link_key_two_primary_assets_share_stays_with_the_one_that_keeps_it() -> None:
    one, two = _asset("Pay roll", _typed("Pay roll")), _asset("Pay  roll", _typed("Pay  roll"), position=2)
    assert one.id is not None and two.id is not None
    before = {one.id: one.name, two.id: two.name}
    plan = store.plan_write([one, two], [store.served_row(one)], {})
    assert plan.delete == [two.id] and store.link_moves(before, plan, {}) == ({}, set())


def test_a_module_row_saved_again_with_a_new_name_keeps_its_primary_asset():
    stored = [_asset("Payments", _ocrq("Payments", "x1"))]
    plan = store.plan_write(stored, [{"name": "Payments platform", "source": "opencrq", "external_id": "x1"}])
    assert plan.delete == [] and len(plan.assets) == 1
    assert plan.assets[0].id == stored[0].id
    # A module's name never renames the primary asset: only a hand record names it.
    assert plan.assets[0].name == "Payments"


def test_a_typed_row_of_a_module_primary_asset_joins_it_with_two_sources():
    stored = [_asset("Payments", _ocrq("Payments", "x1"))]
    plan = store.plan_write(stored, [{"name": "payments ", "owner": "CISO"}])
    assert len(plan.assets) == 1 and not plan.delete
    assert [r.source for r in plan.assets[0].records] == ["opencrq", "manual"]
    assert plan.assets[0].name == "payments"


def test_a_reorder_moves_without_rewriting_records():
    a, b = _asset("A", _typed("A"), position=1), _asset("B", _typed("B"), position=2)
    plan = store.plan_write([a, b], [store.served_row(b), store.served_row(a)])
    assert plan.changed == set() and plan.moved == {0, 1}
    assert [x.position for x in plan.assets] == [1, 2]


def test_the_compact_profile_dump_keeps_its_text_for_a_single_source_row():
    profile = oc.parse_profile({"primary_assets": [{"name": "Billing", "sources": ["manual"]}]})
    assert "sources" not in oc.agent_dump(profile)["primary_assets"][0]
    two = oc.parse_profile({"primary_assets": [{"name": "Billing", "sources": ["opencrq", "manual"]}]})
    assert oc.agent_dump(two)["primary_assets"][0]["sources"] == ["opencrq", "manual"]
    own = oc.parse_profile(
        {
            "primary_assets": [
                {"name": "Mail", "source": "opencrq", "external_id": "x2", "external_ids": {"opencrq": "x2"}}
            ]
        }
    )
    assert "external_ids" not in oc.agent_dump(own)["primary_assets"][0]


def test_the_downgrade_writes_each_primary_asset_back_as_one_entry():
    spec = importlib.util.spec_from_file_location("p5263pasrc01_down", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    asset = {
        "name": "Payments",
        "business_service": "Cards",
        "owner": "CISO",
        "criticality": "critical",
        "asset_names": ["db-01"],
    }
    ocrq = {"source": "opencrq", "external_id": "x1", "sync_id": "s1"}
    typed = {"source": "manual", "external_id": "", "sync_id": ""}
    assert module.entry_of(asset, [ocrq, typed])["source"] == "manual"
    only_ocrq = module.entry_of(asset, [ocrq])
    assert (only_ocrq["source"], only_ocrq["external_id"], only_ocrq["opencrq_asset_id"]) == ("opencrq", "x1", "x1")
    # The release before reads that key; the downgrade writes it for that release alone.
    assert only_ocrq["asset_names"] == ["db-01"]
