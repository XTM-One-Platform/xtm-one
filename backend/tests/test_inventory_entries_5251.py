# SPDX-License-Identifier: Apache-2.0

"""#5251 S4b: primary assets, software rows and shipped products live in the inventory table."""

import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.models.inventory_entries import InventoryEntry
from app.services import domain_settings as ds
from app.services.inventory import entries
from app.services.organization import profile as oc

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "s5251domset01_signals_exposure_policy_cases_settings.py"
)


def _migration() -> Any:
    spec = importlib.util.spec_from_file_location("s5251domset01_entries", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_entry_list_is_a_profile_list_and_never_a_settings_field():
    fields = set(oc.OrganizationProfile.model_fields)
    assert fields >= entries.ENTRY_FIELDS
    assert not entries.ENTRY_FIELDS & ds.SETTINGS_FIELDS
    assert not entries.ENTRY_FIELDS & oc.RECORD_LIST_FIELDS


def test_the_migration_moves_the_lists_the_service_names():
    module = _migration()
    # #5261: the software rows moved on to the Software entities (s5261soft01); the service keeps the rest.
    assert {k: v for k, v in module.ENTRY_KINDS.items() if k != "software"} == entries.ENTRY_KINDS
    assert "software" not in entries.ENTRY_KINDS and "software" in entries.ENTRY_FIELDS
    assert InventoryEntry.__tablename__ == module._ENTRIES
    # Lossless and re-runnable: a kind already there is never copied twice; the key leaves only once copied.
    assert "NOT EXISTS (SELECT 1 FROM inventory_entries" in module._COPY_ENTRIES
    assert "WITH ORDINALITY" in module._COPY_ENTRIES
    assert "EXISTS (SELECT 1 FROM inventory_entries" in module._STRIP_ENTRIES
    assert "ORDER BY x.position" in module._COPY_ENTRIES_BACK


def test_the_stored_profile_json_keeps_no_inventory_list():
    dumped = oc.parse_profile(
        {
            "name": "Acme",
            "primary_assets": [{"name": "Billing"}],
            "software": [{"product": "nginx"}],
            "shipped_products": [{"product": "Acme Agent"}],
        }
    ).model_dump(mode="json")
    kept = ds.without_settings(dumped)
    assert kept["name"] == "Acme"
    assert not set(kept) & entries.ENTRY_FIELDS


def test_the_entry_name_is_the_name_or_the_product():
    assert entries.entry_name("primary_assets", {"name": " Billing "}) == "Billing"
    assert entries.entry_name("shipped_products", {"product": "x" * 300}) == "x" * 200


class _Session:
    """A session double: ``execute`` records the deletes, ``add`` the new entries."""

    def __init__(self) -> None:
        self.added: list[InventoryEntry] = []
        self.deleted = 0
        self.flushed = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, _statement: Any) -> Any:
        self.deleted += 1
        return SimpleNamespace()

    async def flush(self) -> None:
        self.flushed += 1


async def test_a_profile_save_rewrites_only_the_lists_that_changed(monkeypatch):
    stored: dict[str, list[dict[str, Any]]] = {"shipped_products": [{"product": "Acme Agent"}]}

    async def stored_lists(_db: Any, _org: object) -> dict[str, list[dict[str, Any]]]:
        return stored

    monkeypatch.setattr(entries, "stored_lists", stored_lists)
    written: list[list[str]] = []

    async def write_rows(_db: Any, _org: object, rows: Any, **_kwargs: Any) -> bool:
        written.append([r["name"] for r in rows])
        return True

    from app.services.inventory import primary_asset_store

    monkeypatch.setattr(primary_asset_store, "write_rows", write_rows)
    profile = oc.parse_profile(
        {
            "software": [{"product": "nginx"}],
            "shipped_products": [{"product": "Acme Agent"}],
            "primary_assets": [{"name": "Billing"}, {"name": "Mail"}],
        }
    )
    # The stored shipped product is the raw row, not the model's dump: it changed; the primary
    # assets are new; the software is never written to the table (#5261: the Software entities hold it).
    session = _Session()
    org = uuid.uuid4()
    changed = await entries.write_from_profile(session, org, profile)  # type: ignore[arg-type]
    assert changed == ["primary_assets", "shipped_products"]
    # #5263 S2: the primary assets go to the entity store, never to inventory_entries.
    assert written == [["Billing", "Mail"]]
    assert session.deleted == 1 and session.flushed == 1
    assert [(e.kind, e.position, e.name) for e in session.added] == [("shipped_product", 1, "Acme Agent")]
    assert all(e.organization_id == org for e in session.added)


async def test_a_profile_model_without_the_lists_writes_nothing():
    from pydantic import BaseModel

    class Tracked(BaseModel):
        sector: str = ""

    session = _Session()
    assert await entries.write_from_profile(session, uuid.uuid4(), Tracked()) == []  # type: ignore[arg-type]
    assert session.added == [] and session.deleted == 0


async def test_stored_lists_never_reads_without_a_real_session():
    assert await entries.stored_lists(SimpleNamespace(), uuid.uuid4()) == {}
    assert await entries.stored_lists(None, None) == {}


async def test_the_readers_see_the_table_lists_over_the_profile_json(monkeypatch):
    async def stored_fields(_db: Any, _org: object) -> dict[str, Any]:
        return {"posture_target": 70}

    async def stored_lists(_db: Any, _org: object) -> dict[str, list[dict[str, Any]]]:
        return {"primary_assets": [{"name": "Billing", "criticality": "critical"}]}

    monkeypatch.setattr(ds, "stored_fields", stored_fields)
    monkeypatch.setattr(entries, "stored_lists", stored_lists)
    row = SimpleNamespace(organization_id=uuid.uuid4(), profile={"name": "Acme", "software": [{"product": "nginx"}]})
    raw = await ds.stored_profile(None, row)
    assert raw["primary_assets"] == [{"name": "Billing", "criticality": "critical"}]
    assert raw["posture_target"] == 70
    profile = await oc.settings_profile(None, row)  # type: ignore[arg-type]
    assert [(j.name, j.criticality) for j in profile.primary_assets] == [("Billing", "critical")]
