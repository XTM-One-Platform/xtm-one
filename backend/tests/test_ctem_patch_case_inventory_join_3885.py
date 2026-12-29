# SPDX-License-Identifier: Apache-2.0

"""#3885 points 3, 4 and 6: a patch case reads the newest inventory reading per asset and product,
names its provenance, and takes in the inventory assets that run the product below the fix.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.services.ctem.assets import case_flaw, inventory_rows
from app.services.ctem.assets import case_versions as versions


def _row(name: str, version: str, source: str, day: int | None, product: str = "Chrome") -> dict[str, Any]:
    return {
        "name": name,
        "asset_id": f"id-{name}",
        "vendor": "Google",
        "product": product,
        "version": version,
        "sources": [source],
        "platform": "windows",
        "last_seen": datetime(2026, 12, day, tzinfo=UTC) if day else None,
    }


def test_the_newest_reading_of_two_connectors_wins() -> None:
    rows = [_row("laptop-1", "156.0.1", "source-a", 1), _row("laptop-1", "157.0.8103.60", "source-b", 4)]
    kept = case_flaw.newest_readings(rows)
    assert [r["version"] for r in kept] == ["157.0.8103.60"]
    by_asset = inventory_rows.versions_on_assets(
        kept, product_label="Google Chrome", fixed_version="157.0.8103.50", platform_neutral=True
    )
    assert by_asset["laptop-1"]["status"] == "fixed"
    # The older connector synced later: its reading wins, whatever its name.
    rows[0]["last_seen"] = datetime(2026, 12, 5, tzinfo=UTC)
    assert [r["version"] for r in case_flaw.newest_readings(rows)] == ["156.0.1"]


def test_an_undated_row_counts_only_without_a_dated_one() -> None:
    rows = [_row("laptop-1", "unknown", "source-a", None), _row("laptop-1", "157.1", "source-b", 2)]
    assert [r["version"] for r in case_flaw.newest_readings(rows)] == ["157.1"]
    alone = [_row("laptop-2", "156.0", "source-a", None)]
    assert case_flaw.newest_readings(alone) == alone


def test_the_provenance_names_the_newest_source_and_its_sync_date() -> None:
    rows = [_row("laptop-1", "156.0.1", "source-a", 1), _row("laptop-1", "157.0", "source-b", 4)]
    assert inventory_rows.reading_provenance(rows) == {
        "sources": ["source-b"],
        "synced_at": datetime(2026, 12, 4, tzinfo=UTC).isoformat(),
    }
    assert inventory_rows.reading_provenance([_row("x", "1", "s", None)]) is None


def test_an_inventory_asset_below_the_fix_joins_the_case_and_a_fixed_one_does_not() -> None:
    answer = {
        "assets": [{"name": "laptop-1", "issue_count": 1, "open_issue_count": 1, "kev": False, "max_cvss": 8.8}],
        "asset_count": 1,
        "more_assets": 0,
    }
    merged = {
        "laptop-1": {"asset_id": "a1", "versions": ["Google Chrome 157.1"], "sources": ["s"], "status": "fixed"},
        "laptop-2": {"asset_id": "a2", "versions": ["Google Chrome 150.0"], "sources": ["s"], "status": "below_fixed"},
        "laptop-3": {"asset_id": "a3", "versions": ["Google Chrome 158.0"], "sources": ["s"], "status": "fixed"},
    }
    shown = versions.exposed_first(versions.join_patch_assets(answer, merged, {"laptop-2": "LAPTOP-2"}))
    names = [a["name"] for a in shown["assets"]]
    assert names == ["LAPTOP-2", "laptop-1"]
    joined = shown["assets"][0]
    assert joined["joined_from"] == versions.JOINED_FROM_INVENTORY and joined["status"] == "below_fixed"
    assert (shown["asset_count"], shown["joined_count"], shown["exposed_count"], shown["fixed_count"]) == (2, 1, 1, 1)
    assert shown["version_source"] == "inventory" and shown["assets"][1]["in_inventory"] is True


def test_a_joined_asset_shows_its_name_not_its_name_key() -> None:
    row = {**_row("laptop-2", "150.0", "source-a", 3), "display": "LAPTOP-2"}
    states = inventory_rows.patch_product_states("Google Chrome", "157.0.8103.50", [row])
    assert states["laptop-2"]["shown"] == "LAPTOP-2"
    assert states["laptop-2"]["seen"]["status"] == "below_fixed"
    assert states["laptop-2"]["reading"] == {
        "sources": ["source-a"],
        "synced_at": datetime(2026, 12, 3, tzinfo=UTC).isoformat(),
    }


def test_no_inventory_asset_joins_when_issue_assets_pass_the_cap() -> None:
    answer = {
        "assets": [{"name": "laptop-1", "issue_count": 1, "open_issue_count": 1, "kev": False, "max_cvss": 8.8}],
        "asset_count": versions.MAX_ASSETS + 1,
        "more_assets": versions.MAX_ASSETS,
    }
    merged = {
        "laptop-past-cap": {
            "asset_id": "a9",
            "versions": ["Google Chrome 150.0"],
            "sources": ["s"],
            "status": "below_fixed",
        },
    }
    joined = versions.join_patch_assets(answer, merged)
    assert (joined["joined_count"], joined["asset_count"]) == (0, versions.MAX_ASSETS + 1)
    assert [a["name"] for a in joined["assets"]] == ["laptop-1"]


class _Result:
    def all(self) -> list[Any]:
        return []


class _Db:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result()


async def test_the_every_asset_read_keeps_the_newest_reading_in_sql_and_is_bounded(monkeypatch: Any) -> None:
    import uuid

    from sqlalchemy.dialects.postgresql.base import PGDialect

    from app.services.inventory import software_store

    async def _stored(_db: Any, _org: Any) -> tuple[str, ...]:
        return ("chrome",)

    # #6303: the read binds the organization's stored keys, read once per cache window.
    monkeypatch.setattr(software_store, "stored_product_keys", _stored)
    db = _Db()
    rows = await inventory_rows.read_asset_rows(db, uuid.uuid4(), ("chrome",), None)  # type: ignore[arg-type]
    assert rows == []
    sql = str(db.statements[0].compile(dialect=PGDialect())).lower()  # type: ignore[no-untyped-call]
    assert "over (partition by" in sql and "limit" in sql
    named = _Db()
    await inventory_rows.read_asset_rows(named, uuid.uuid4(), ("chrome",), ["laptop-1"])  # type: ignore[arg-type]
    assert "over (" not in str(named.statements[0].compile(dialect=PGDialect())).lower()  # type: ignore[no-untyped-call]
