# SPDX-License-Identifier: Apache-2.0

"""#6772: an asset the inventory lists no software on is not "not affected": nothing was read there."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_gate_products as gate_products
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
READ, NEVER = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"


@asynccontextmanager
async def _nested() -> Any:
    yield


DB: Any = SimpleNamespace(begin_nested=_nested)
CASE: Any = SimpleNamespace(
    id="c1",
    organization_id="o1",
    remediation_kind="patch",
    product_label="Example Editor",
    fixed_version="2.0",
    fixed_versions=None,
)


def _answer(*asset_ids: str, **row: Any) -> dict[str, Any]:
    rows = [
        {"name": f"host-{a[-1]}", "asset_id": a, "in_inventory": True, "product_read": False, **row} for a in asset_ids
    ]
    return {"version_source": "inventory", "assets": rows, "asset_count": len(rows), "exposed_count": len(rows)}


def _listed(monkeypatch: pytest.MonkeyPatch, *asset_ids: str) -> list[list[str]]:
    asked: list[list[str]] = []

    async def read(_db: Any, _organization_id: Any, ids: Any) -> set[str]:
        asked.append(list(ids))
        return set(asset_ids)

    monkeypatch.setattr(gate_products, "with_software_listed", read)
    return asked


def _verdict(row: dict[str, Any], days: int = 1) -> close_reasons.Verdict:
    seen = {str(row["asset_id"]): ("scanner", NOW - timedelta(days=days))}
    return close.member_verdict(row, now=NOW, stale_days=30, seen=seen)


async def test_only_the_asset_with_software_listed_is_set_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _listed(monkeypatch, READ)
    answer = _answer(READ, NEVER)
    answer["assets"].append({"name": "host-3", "asset_id": "a3", "in_inventory": True, "product_read": True})
    await versions.mark_software_known(DB, CASE, answer)
    versions.set_apart_unaffected(answer)
    rows = {r["asset_id"]: r for r in answer["assets"]}
    assert (rows[READ]["affected"], rows[READ]["apart_reason"]) == (False, versions.APART_PRODUCT_NOT_SEEN)
    assert (rows[NEVER]["affected"], rows[NEVER]["unread_reason"]) == (True, versions.NO_SOFTWARE_LISTED)
    assert "apart_reason" not in rows[NEVER] and "unread_reason" not in rows[READ]
    assert (answer["not_affected_count"], answer["exposed_count"]) == (1, 1)
    assert asked == [[READ, NEVER]], "one read, for the rows that could be set apart"
    assert not any(key.startswith("_") for row in answer["assets"] for key in row), "the fact is not served"


async def test_a_software_read_that_fails_sets_nothing_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any) -> set[str]:
        raise RuntimeError("inventory down")

    monkeypatch.setattr(gate_products, "with_software_listed", broken)
    answer = _answer(READ, NEVER)
    await versions.mark_software_known(DB, CASE, answer)
    versions.set_apart_unaffected(answer)
    assert all(r["affected"] and "unread_reason" not in r and "apart_reason" not in r for r in answer["assets"])
    assert answer["not_affected_count"] == 0
    assert not close.settles([_verdict(r) for r in answer["assets"]])


def test_the_close_pass_reads_it_exposed_until_it_is_stale() -> None:
    row = {"name": "host-2", "asset_id": NEVER, "in_inventory": True, "product_read": False, "affected": True}
    row["unread_reason"] = versions.NO_SOFTWARE_LISTED
    fresh = _verdict(row)
    assert (fresh.verdict, fresh.never_read) == (close.EXPOSED, True)
    assert "no software listed in the inventory" in fresh.line
    assert not close.settles([fresh])
    assert _verdict(row, days=31).verdict == close.STALE
    # What its source or its signal proves is not a missing reading.
    assert _verdict({**row, "open_at_source": "scanner"}).never_read is False
    assert _verdict({**row, "signal_version": "1.0"}).never_read is False


def test_the_page_says_no_software_is_listed_and_what_to_check() -> None:
    asset = {"name": "host-2", "asset_id": NEVER, "in_inventory": True, "product_read": False, "affected": True}
    out = table.fold(
        affected={"assets": [{**asset, "unread_reason": versions.NO_SOFTWARE_LISTED}]},
        findings=[],
        products=[("Example Editor", "2.0")],
        case_fixed_version="2.0",
        remediation_kind="patch",
        now=NOW,
    )
    (row,) = out["rows"]
    assert (row["state"], row["state_reason"], row["affected"]) == ("no_data", table.NO_SOFTWARE_REASON, True)
    closing = out["closing"]
    assert closing["closable"] is False
    assert closing["blockers"] == ["1 device with no data (no software listed in the inventory on 1)"]
    assert "check the product on the device itself" in closing["decision"]
