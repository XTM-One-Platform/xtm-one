# SPDX-License-Identifier: Apache-2.0

"""#6705 on PostgreSQL: the asset table never reads a name several inventory assets carry as one device.

The marker and the close count every asset of that name. The table says so too: what is read stays on the row, never
as one computer's, and it is never "fixed" while one of the assets is not read.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import update

from app.models.ctem_case import CtemCase
from app.models.organization_asset import OrganizationAssetSource
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as unaffected
from tests.test_ctem_case_former_name_6705_postgres import OTHER, _known_as, _shared
from tests.test_ctem_unaffected_close_hold_6661_postgres import NOW
from tests.test_ctem_upgrade_case_one_device_list_6705_postgres import (
    BELOW,
    FIX,
    A,
    B,
    _hops,
    _recomputed,
    _signal,
    _statements,
    session,
)

__all__ = ["session"]
pytestmark = [pytest.mark.integration, pytest.mark.parametrize("kind", ["upgrade", "patch"])]

CLOSES = "Every device is fixed, not affected or accepted: the case closes at its next check."


async def _page(session: Any, case: CtemCase, **issue: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(the row of B, the whole table)`` as the page and ``get_ctem_case`` read them."""
    issues = [{"assets": [A, B], "open": True, **issue}]
    affected = await table.affected_for_case(session, case, {"issues": issues})
    read = (await table.read(session, case, affected))["asset_table"]
    return next(r for r in read["rows"] if r["name"] == B), read


async def _closed(session: Any, case: CtemCase) -> bool:
    """Whether the recompute closes the case, or for a patch case the pass over the ones no member of which is exposed."""
    if await _recomputed(session, case) == "resolved":
        return True
    await unaffected.close_unaffected_patch_cases(session, now=NOW)
    await session.refresh(case)
    return case.state == "resolved"


def _versions(row: dict[str, Any]) -> set[str]:
    return {v.rpartition(" ")[2] for v in row["running_versions"]}


async def _device_id(session: Any, asset_id: str, device: str) -> None:
    source = OrganizationAssetSource
    await session.execute(update(source).where(source.asset_id == uuid.UUID(asset_id)).values(external_id=device))


async def test_one_asset_not_read_is_never_fixed(session: Any, kind: str) -> None:
    case, _a, twins = await _shared(session, FIX, None, kind=kind)
    row, read = await _page(session, case)
    assert (row["asset_id"], row["ambiguous"], row["inventory_matches"]) == (None, True, 2)
    assert row["inventory_candidates"] == sorted(twins)
    assert (row["state"], _versions(row)) == ("no_data", {FIX})
    assert row["state_reason"] == "name carried by 2 inventory assets: a person picks the device"
    assert not any(k.startswith("_") for k in row)
    closing = read["closing"]
    assert closing["closable"] is False and "1 device with an ambiguous name" in closing["text"]
    assert await _closed(session, case) is False


@pytest.mark.parametrize("held", [(FIX, BELOW), (BELOW, FIX), (BELOW, None)])
async def test_one_asset_below_the_fix_is_exposed_and_not_one_computer(
    session: Any, kind: str, held: tuple[str | None, ...]
) -> None:
    case, _a, _twins = await _shared(session, *held, kind=kind)
    row, read = await _page(session, case)
    assert (row["asset_id"], row["ambiguous"], row["state"]) == (None, True, "exposed")
    assert _versions(row) == {v for v in held if v}
    assert row["state_reason"].startswith("name carried by 2 inventory assets, one of them runs")
    assert row["second_copy"] is None
    assert "at or above" in read["closing"]["text"] and read["total"] == 2


async def test_every_asset_on_the_fix_closes(session: Any, kind: str) -> None:
    case, _a, _twins = await _shared(session, FIX, FIX, kind=kind)
    row, read = await _page(session, case)
    assert (row["asset_id"], row["ambiguous"], row["state"]) == (None, True, "fixed")
    assert row["state_reason"] == "every inventory asset of this name runs a version at or above the fix"
    assert (read["closing"]["closable"], read["closing"]["text"]) == (True, CLOSES)
    assert await _closed(session, case) is True


async def test_no_asset_read_stays_as_it_was(session: Any, kind: str) -> None:
    case, _a, _twins = await _shared(session, None, None, kind=kind)
    row, _read = await _page(session, case)
    assert (row["ambiguous"], row["state"], row["running_versions"]) == (True, "no_data", [])


@pytest.mark.parametrize("settled", [0, 1], ids=["on the fix", "below the fix"])
async def test_a_source_device_id_settles_the_name(session: Any, kind: str, settled: int) -> None:
    """One row on that asset, with what it runs alone."""
    case, _a, twins = await _shared(session, FIX, BELOW, kind=kind)
    for number, twin in enumerate(twins):
        await _device_id(session, twin, f"edr-{number}")
    await _signal(session, case, names=B, evidence={"cve": "CVE-2026-1001", "device_id": f"edr-{settled}"})
    row, _read = await _page(session, case)
    assert (row["asset_id"], row["ambiguous"]) == (twins[settled], False)
    assert _versions(row) == {(FIX, BELOW)[settled]}
    assert row["state"] == ("fixed", "exposed")[settled]


async def test_another_name_of_the_case_settles_the_name(session: Any, kind: str) -> None:
    case, _a, twins = await _shared(session, FIX, None, kind=kind)
    await _known_as(session, case.organization_id, twins[0], OTHER)
    row, _read = await _page(session, case, asset_aliases={B: [OTHER]})
    assert (row["asset_id"], row["ambiguous"], row["state"]) == (twins[0], False, "fixed")


async def test_a_device_id_the_inventory_does_not_hold_settles_nothing(session: Any, kind: str) -> None:
    """#6688: the close is held then, so the table never says it closes."""
    case, _a, twins = await _shared(session, FIX, None, kind=kind)
    await _known_as(session, case.organization_id, twins[0], OTHER)
    await _signal(session, case, assets=[], primary_assets=_hops(OTHER))
    await _signal(session, case, evidence={"cve": "CVE-2026-1001", "device_id": "edr-gone"}, assets=[B])
    row, read = await _page(session, case, asset_aliases={B: [OTHER]})
    assert (row["ambiguous"], row["state"], read["closing"]["closable"]) == (True, "no_data", False)


async def test_a_ticket_lists_a_name_read_in_part(session: Any, kind: str) -> None:
    case, _a, _twins = await _shared(session, FIX, None, kind=kind)
    scope = await versions.ticket_scope(session, case, [{"assets": [A, B], "open": True}])
    assert (scope or {}).get("names") == (None if kind == "upgrade" else [B])


async def test_a_case_with_no_shared_name_reads_one_statement_more(session: Any, kind: str) -> None:
    """#6247: the names are checked in one statement; the rest is read only when one is shared."""
    case, _a, _twins = await _shared(session, FIX, kind=kind)
    with _statements(session) as seen:
        await versions.assets_for_case(session, case, [{"assets": [A, B], "open": True}])
    assert sum("HAVING" in s for s in seen) == 1
    assert not any("organization_asset_records" in s for s in seen)
