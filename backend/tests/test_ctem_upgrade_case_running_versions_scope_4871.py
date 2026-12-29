# SPDX-License-Identifier: Apache-2.0

"""#4871: an upgrade case's running versions count the case's own assets, newest reading first.

The inventory reports 7-Zip on four laptops through two sources. On laptop-2..4 the MDM row is
older and below the fix, the EDR row newer and above it; laptop-1 is the case's own asset. The
case's card counts laptop-1 alone, the three others are ``same_product_elsewhere`` (named), each
row names its assets, and an older reading that disagrees is named with its date, never counted.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows

OLD = datetime(2026, 12, 1, tzinfo=UTC)
NEW = datetime(2026, 12, 10, tzinfo=UTC)
FIX = "24.09"


def _row(asset: str, version: str, source: str, seen: datetime) -> dict[str, Any]:
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": "Igor Pavlov",
        "product": "7-Zip",
        "version": version,
        "sources": [source],
        "platform": "windows",
        "last_seen": seen,
        "raw_product": "7-Zip",
    }


FOUND = [
    _row("laptop-1", "23.01", "defender", NEW),
    *(_row(f"laptop-{n}", "22.01", "intune", OLD) for n in (2, 3, 4)),
    *(_row(f"laptop-{n}", "24.09", "defender", NEW) for n in (2, 3, 4)),
]


class _Db:
    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


def _patch(monkeypatch: pytest.MonkeyPatch, found: list[dict[str, Any]], scope: set[str]) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def read(*_a: Any, **k: Any) -> list[dict[str, Any]]:
        seen["readings"] = k.get("readings")
        return found

    async def ids(*_a: Any, **_k: Any) -> set[str]:
        return scope

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)
    monkeypatch.setattr(versions, "_read_scope_ids", ids)
    return seen


async def _read(scope_names: list[str] | None, *, with_devices: bool = False) -> dict[str, Any] | None:
    return await versions.read_running_versions(
        _Db(),  # type: ignore[arg-type]
        uuid.uuid4(),
        product_label="7-Zip",
        fixed_version=FIX,
        with_devices=with_devices,
        newest_reading=True,
        scope_names=scope_names,
        case_view=True,
    )


@pytest.mark.asyncio
async def test_the_totals_count_the_case_assets_and_the_others_are_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, FOUND, {"id-laptop-1"})
    answer = await _read(["laptop-1"])
    assert answer is not None
    assert seen["readings"] == 2
    assert answer["asset_count"] == 1
    assert (answer["assets_below_fixed"], answer["assets_on_fixed"]) == (1, 0)
    assert answer["inventory_scope"] == "case"
    elsewhere = answer["same_product_elsewhere"]
    assert elsewhere["asset_count"] == 3
    assert elsewhere["asset_names"] == ["LAPTOP-2", "LAPTOP-3", "LAPTOP-4"]
    assert [r["asset_names"] for r in answer["versions"]] == [["LAPTOP-1"]]


@pytest.mark.asyncio
async def test_a_stale_reading_never_counts_below_the_fix_and_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, FOUND, set())
    answer = await _read(None, with_devices=True)
    assert answer is not None
    assert answer["inventory_scope"] == "product"
    # laptop-2..4: the newer EDR reading (24.09) decides, the older MDM reading (22.01) is never counted.
    for n in (2, 3, 4):
        assert answer["devices"][f"id-laptop-{n}"]["status"] == "fixed"
    assert (answer["assets_below_fixed"], answer["assets_on_fixed"]) == (1, 3)
    row = next(r for r in answer["versions"] if r["version"] == "24.09")
    assert row["asset_names"] == ["LAPTOP-2", "LAPTOP-3", "LAPTOP-4"]
    named = {d["asset_name"]: d for d in answer["disagreements"]}
    assert sorted(named) == ["LAPTOP-2", "LAPTOP-3", "LAPTOP-4"]
    assert named["LAPTOP-2"]["versions"] == ["24.09"]
    assert named["LAPTOP-2"]["sources"] == ["defender"]
    assert named["LAPTOP-2"]["older"] == {"sources": ["intune"], "synced_at": OLD.isoformat(), "versions": ["22.01"]}
    assert answer["more_disagreements"] == 0


@pytest.mark.asyncio
async def test_fixed_in_inventory_reads_the_newest_reading_of_the_case_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [*(r for r in FOUND if r["name"] != "laptop-1"), _row("laptop-9", "22.01", "intune", NEW)]
    _patch(monkeypatch, found, {"id-laptop-2", "id-laptop-3"})
    answer = await _read(["laptop-2", "laptop-3"])
    assert answer is not None
    assert answer["asset_count"] == 2
    assert versions.all_on_fixed(answer)
    assert answer["same_product_elsewhere"]["asset_count"] == 2


def test_disagreement_lists_only_an_older_reading_of_another_version() -> None:
    same = [_row("a", "24.09", "intune", OLD), _row("a", "24.09", "defender", NEW)]
    assert versions.reading_disagreements(same, "7-Zip") == []


@pytest.mark.asyncio
async def test_for_case_scopes_an_upgrade_case_to_the_assets_its_signals_name(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def evidences(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"cve_id": "CVE-2025-0411"}]

    async def members(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"assets": ["laptop-1"], "open": True}, {"assets": ["laptop-1", "LAPTOP-5"], "open": True}]

    async def read(*_a: Any, **k: Any) -> dict[str, Any]:
        captured.update(k)
        return {}

    monkeypatch.setattr(versions, "_signal_evidences", evidences)
    monkeypatch.setattr(versions, "signal_member_issues", members)
    monkeypatch.setattr(versions, "read_running_versions", read)
    case = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label="7-Zip",
        fixed_version=FIX,
        fixed_versions={},
        validations=[],
    )
    await versions.for_case(_Db(), case)  # type: ignore[arg-type]
    assert captured["scope_names"] == ["laptop-1", "LAPTOP-5"]
    assert captured["newest_reading"] is True
    assert captured["case_view"] is True
