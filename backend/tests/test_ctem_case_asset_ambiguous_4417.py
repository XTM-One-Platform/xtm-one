# SPDX-License-Identifier: Apache-2.0

"""#4417: a case's affected host that several inventory assets carry is never "not in the inventory".

Two inventory assets with the same ``name_key`` (one record per source, not merged) made the name
lookup drop the name, so the row read as absent from the inventory. The read now marks such a row
``ambiguous`` with ``inventory_matches`` (no ``asset_id``, never a guessed match) and leaves the
name off the case-level "not in the inventory" list. One match and no match keep their behaviour.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from app.services import ctem_case_assets as case_assets

ORG = uuid.uuid4()
ONE = uuid.uuid4()
TWIN_A = uuid.uuid4()
TWIN_B = uuid.uuid4()


class _Result(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """Answers every name lookup with the inventory rows, every source read with none."""

    def __init__(self, assets: list[tuple[Any, ...]]):
        self.assets = assets
        self.reads = 0

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, statement: Any) -> _Result:
        self.reads += 1
        text = str(statement)
        return _Result(self.assets if "organization_assets.name_key" in text else [])


class _Broken(_Db):
    async def execute(self, statement: Any) -> _Result:
        raise RuntimeError("store down")


def _db() -> _Db:
    return _Db(
        [
            (ONE, "one.example", "one.example"),
            (TWIN_A, "srv-01", "srv-01"),
            (TWIN_B, "SRV-01", "srv-01"),
        ]
    )


@pytest.mark.asyncio
async def test_a_name_two_assets_carry_is_ambiguous_with_its_count_and_no_asset_id() -> None:
    row: dict[str, Any] = {"name": "srv-01", "provenance": "issue", "issue_count": 1}
    await case_assets.resolve_named_rows(cast(Any, _db()), ORG, [row])
    case_assets.mark_inventory_rows([row])
    assert row["ambiguous"] is True and row["inventory_matches"] == 2
    assert row["resolved"] is False
    assert "asset_id" not in row and row.get("in_inventory") is not True


@pytest.mark.asyncio
async def test_one_match_resolves_and_no_match_is_not_ambiguous() -> None:
    one: dict[str, Any] = {"name": "One.Example", "provenance": "issue"}
    ghost: dict[str, Any] = {"name": "ghost-01", "provenance": "issue"}
    await case_assets.resolve_named_rows(cast(Any, _db()), ORG, [one, ghost])
    case_assets.mark_inventory_rows([one, ghost])
    assert one["asset_id"] == str(ONE) and one["in_inventory"] is True and "ambiguous" not in one
    assert ghost["resolved"] is False and "ambiguous" not in ghost and "inventory_matches" not in ghost


@pytest.mark.asyncio
async def test_lookup_names_answers_the_ambiguous_names_apart_with_capped_ids() -> None:
    found = await case_assets.lookup_names(cast(Any, _db()), ORG, ["srv-01", "one.example", "ghost-01"])
    assert found is not None
    single, ambiguous = found
    assert set(single) == {"one.example"}
    assert ambiguous == {"srv-01": {"count": 2, "asset_ids": sorted([str(TWIN_A), str(TWIN_B)])}}
    many = _Db([(uuid.uuid4(), "h", "h") for _ in range(case_assets.AMBIGUOUS_IDS_CAP + 5)])
    found_many = await case_assets.lookup_names(cast(Any, many), ORG, ["h"])
    assert found_many is not None
    assert found_many[1]["h"]["count"] == case_assets.AMBIGUOUS_IDS_CAP + 5
    assert len(found_many[1]["h"]["asset_ids"]) == case_assets.AMBIGUOUS_IDS_CAP


@pytest.mark.asyncio
async def test_resolve_names_still_leaves_an_ambiguous_name_out() -> None:
    resolved = await case_assets.resolve_names(cast(Any, _db()), ORG, ["srv-01", "one.example"])
    assert resolved is not None and set(resolved) == {"one.example"}


@pytest.mark.asyncio
async def test_an_ambiguous_host_is_dropped_from_the_not_in_inventory_list() -> None:
    kept = await case_assets.drop_ambiguous_names(cast(Any, _db()), ORG, ["SRV-01", "ghost-01", "one.example"])
    # The ambiguous host is held; the absent one stays; order and spelling kept.
    assert kept == ["ghost-01", "one.example"]


@pytest.mark.asyncio
async def test_an_unreadable_store_or_no_names_keeps_the_list() -> None:
    assert await case_assets.drop_ambiguous_names(cast(Any, _Broken([])), ORG, ["srv-01"]) == ["srv-01"]
    assert await case_assets.drop_ambiguous_names(cast(Any, _db()), None, ["srv-01"]) == ["srv-01"]
    assert await case_assets.drop_ambiguous_names(cast(Any, _db()), ORG, None) == []


def test_both_case_reads_drop_the_ambiguous_hosts() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app"
    page = (root / "api" / "v1" / "ctem_cases.py").read_text(encoding="utf-8")
    tool = (root / "services" / "builtin_tools" / "ctem_cases.py").read_text(encoding="utf-8")
    assert "case_assets.drop_ambiguous_names(" in page
    assert "case_assets.drop_ambiguous_names(" in tool
