# SPDX-License-Identifier: Apache-2.0

"""#5263 S1: primary assets are inventory entities, one record per source, merged by name."""

import importlib.util
import uuid
from pathlib import Path
from typing import Any

from app.models.inventory_primary_assets import (InventoryPrimaryAsset,
                                                 InventoryPrimaryAssetRecord)
from app.services.inventory import primary_assets as pa

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "p5263pasrc01_primary_assets_multi_source.py"
)


def _migration() -> Any:
    spec = importlib.util.spec_from_file_location("p5263pasrc01", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _opencrq_rows(n: int) -> list[dict[str, Any]]:
    return [
        {
            "name": f"Business service {i}",
            "criticality": "critical" if i % 2 else "high",
            "owner": "Finance",
            "source": "opencrq",
            "external_id": f"ocrq-{i}",
            "sync_id": "8161cab6",
        }
        for i in range(1, n + 1)
    ]


def test_the_tables_carry_no_source_specific_field():
    columns = set(InventoryPrimaryAsset.__table__.columns.keys()) | set(
        InventoryPrimaryAssetRecord.__table__.columns.keys()
    )
    assert not {c for c in columns if "opencrq" in c}
    assert {"source", "external_id", "sync_id"} <= set(InventoryPrimaryAssetRecord.__table__.columns.keys())
    assert "sources" in InventoryPrimaryAsset.__table__.columns


def test_nine_opencrq_rows_merge_into_nine_primary_assets_of_source_opencrq():
    rows = _opencrq_rows(9)
    merged = pa.merge_records(pa.SourceRecord.from_row(r) for r in rows)
    assert len(merged) == 9
    assert all(m.sources == ["opencrq"] for m in merged)
    assert [m.key for m in merged] == [pa.name_key(r["name"]) for r in rows]
    # The migration applies the same rule to the stored rows.
    assert len(_migration().merge(rows)) == 9


def test_a_typed_row_and_an_opencrq_row_of_one_name_are_one_primary_asset_with_two_sources():
    typed = {"name": "Payments platform", "criticality": "critical", "owner": "", "source": "manual"}
    ocrq = {
        "name": "payments PLATFORM ",
        "criticality": "medium",
        "owner": "Finance",
        "source": "opencrq",
        "external_id": "x1",
    }
    merged = pa.merge_records([pa.SourceRecord.from_row(ocrq), pa.SourceRecord.from_row(typed)])
    assert len(merged) == 1
    row = merged[0].as_row()
    assert row["sources"] == ["opencrq", "manual"]
    # The typed row names it and wins on a field it fills; the module fills what it leaves empty.
    assert row["name"] == "Payments platform"
    assert row["criticality"] == "critical"
    assert row["owner"] == "Finance"
    migrated = _migration().merge([ocrq, typed])
    assert len(migrated) == 1 and migrated[0]["name"] == "Payments platform"
    assert [r["source"] for r in migrated[0]["records"]] == ["opencrq", "manual"]


def test_a_source_that_renames_its_row_keeps_one_primary_asset():
    first = pa.SourceRecord(source="opencrq", external_id="x1", name="Payments")
    renamed = pa.SourceRecord(source="opencrq", external_id="x1", name="Payments platform")
    merged = pa.merge_records([first, renamed])
    assert len(merged) == 1


def test_a_row_saved_before_1134_with_only_its_opencrq_id_becomes_an_opencrq_record():
    module = _migration()
    legacy = module.record_of({"name": "Billing", "opencrq_asset_id": "abc"})
    assert legacy is not None
    assert (legacy["source"], legacy["external_id"]) == ("opencrq", "abc")
    # On a typed row the key was a link only: the row stays typed and the key is dropped.
    typed = module.record_of({"name": "Billing", "source": "manual", "opencrq_asset_id": "abc"})
    assert typed is not None
    assert (typed["source"], typed["external_id"]) == ("manual", "")
    assert "opencrq_asset_id" not in typed["fields"]


def test_the_links_keep_resolving_the_key_is_the_one_they_hold():
    # organization_primary_asset_links.primary_asset_key is the name stripped and case-folded.
    assert pa.name_key("  Payments Platform ") == "payments platform"
    assert _migration()._key("  Payments Platform ") == pa.name_key("  Payments Platform ")


def test_the_migration_ids_are_stable_across_runs_and_its_inserts_skip_rows_already_there():
    module = _migration()
    org = uuid.uuid4()
    assert module.asset_id_of(org, "payments") == module.asset_id_of(org, "payments")
    assert module.asset_id_of(org, "payments") != module.asset_id_of(uuid.uuid4(), "payments")
    source = _MIGRATION.read_text()
    assert source.count("ON CONFLICT") == 2
    # One parent, whichever head main has when the migration lands (it is re-pointed, never pinned here).
    assert isinstance(module.down_revision, str) and module.down_revision


def test_a_row_with_no_name_is_left_out():
    assert pa.merge_records([pa.SourceRecord(source="manual", external_id="", name="  ")]) == []
    assert _migration().record_of({"name": ""}) is None
