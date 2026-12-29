# SPDX-License-Identifier: Apache-2.0

"""#6773 on PostgreSQL: a renamed computer a case names by its former name, when another one shows its new name.

The list, the page, the ticket scope and the close pass read the same devices, in any order of the issues.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_open
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_host_join_6596_postgres import NOW, _alone
from tests.test_ctem_same_name_devices_6688_postgres import DEVICE, World, _rows, world

__all__ = ["_alone", "world"]
pytestmark = pytest.mark.integration

NEW, OLD_A, OLD_B = "host-new", "old-a", "old-b"
FIX, BELOW = "26.7", "26.5"
#: A build the inventory did not read: neither on the fix nor below it.
UNREAD = ""


async def _computer(world: World, former: str, version: str, *devices: str) -> str:
    """A macOS computer that shows ``host-new``, known as *former* to a source record."""
    asset_id = await world.asset(NEW, *devices)
    held = await world.session.get(OrganizationAsset, uuid.UUID(asset_id))
    held.fields = {
        "os_family": {"value": "macOS", "source": "scanner"},
        "os_version": {"value": version, "source": "scanner"},
    }
    world.session.add(
        OrganizationAssetRecord(
            organization_id=world.org,
            source="scanner",
            external_id=uuid.uuid4().hex,
            asset_id=held.id,
            name=former,
            name_key=former,
        )
    )
    world.case.fixed_versions = {"macOS": FIX}
    await world.session.commit()
    return asset_id


async def _issue(world: World, *names: str, cve: str = "CVE-2026-2000") -> None:
    """One issue of the case that names *names*, with no device id."""
    signal = await world.signal("", cve=cve)
    signal.source_provider, signal.source_external_id = "opencti", None
    signal.evidence, signal.decision = {"cve_id": cve}, {"outcome": "case", "reconcile": {"assets": list(names)}}
    assert await case_open.join_case(world.session, signal, world.case, now=NOW)
    await world.session.commit()


async def _verdicts(world: World) -> dict[str, str]:
    """Per device name, the verdict of the close pass."""
    signals = list((await world.session.scalars(select(CtemSignal))).all())
    case = await world.session.get(CtemCase, world.case_id)
    found = await close.decide_case(world.session, case, signals, now=NOW + timedelta(hours=1), stale_days=30)
    return {v.name: v.verdict for v in found}


async def _ticket(world: World, issues: list[dict[str, Any]] | None) -> set[str]:
    """The devices the ticket lists, from the rendered *issues* or from the signals of the case."""
    case = await world.session.get(CtemCase, world.case_id)
    scope = await versions.ticket_scope(world.session, case, issues)
    assert not (scope or {}).get("joined"), "every device below the fix is a member"
    return {n.lower() for n in (scope or {}).get("names") or ()}


async def _list_count(world: World) -> int:
    """The device count of the case's row in the list."""
    cases = await store.list_cases(world.session, organization_id=world.org, vertical="cyber")
    view = await view_of.viewer_view(world.session, str(world.admin), "cyber")
    (row,), _counts = view_of.list_for_viewer(cases, view, open_only=True)
    return int(row["asset_count"])


def _labels(*assets: str) -> set[str]:
    return {f"{NEW} ({a[:8]})" for a in assets}


async def _check(world: World, exposed: set[str], fixed: set[str], names: set[str]) -> None:
    """Every reader of the case answers these devices, under these names."""
    page: dict[str, Any] = await world.page()
    rows = _rows(page)
    assert {a for a, r in rows.items() if r["state"] == "fixed"} == fixed, rows
    assert set(rows) == exposed | fixed and not any(r.get("ambiguous") for r in rows.values())
    assert {r["name"] for r in rows.values()} == names
    count = len(exposed | fixed)
    assert page["asset_count"] == page["asset_table"]["total"] == page["owner_basis"]["affected"] == count
    assert {a["asset_id"] for a in page["assets"]} == exposed | fixed
    assert not any(a.get("ambiguous") for a in page["assets"])
    for asset in exposed | fixed:
        assert await world.lists(asset=asset)
    assert await _list_count(world) == count
    wanted = {rows[a]["name"].lower() for a in exposed}
    assert await _ticket(world, page["issues"]) == wanted
    verdicts = await _verdicts(world)
    assert set(verdicts) == {n.lower() for n in names}
    assert {n for n, v in verdicts.items() if v == close.EXPOSED} == wanted
    closes = await close.close_unaffected_patch_cases(world.session, now=NOW + timedelta(hours=1))
    assert closes == (0 if exposed else 1)


@pytest.mark.parametrize("version", [FIX, BELOW, UNREAD], ids=["on the fix", "below", "not read"])
async def test_a_former_name_keeps_its_computer(world: World, version: str) -> None:
    held = await _computer(world, OLD_A, version)
    await _computer(world, OLD_B, FIX)
    await _issue(world, OLD_A)
    await _check(world, set() if version == FIX else {held}, {held} if version == FIX else set(), {NEW})


@pytest.mark.parametrize("version", [FIX, BELOW, UNREAD], ids=["on the fix", "below", "not read"])
@pytest.mark.parametrize("order", [(OLD_A, OLD_B), (OLD_B, OLD_A)], ids=["a first", "b first"])
@pytest.mark.parametrize("apart", [True, False], ids=["two issues", "one issue"])
async def test_two_renamed_computers_are_two_rows(
    world: World, version: str, order: tuple[str, str], apart: bool
) -> None:
    """The case never closes while the second one is below the fix or not read."""
    first, second = await _computer(world, OLD_A, FIX), await _computer(world, OLD_B, version)
    if apart:
        for number, name in enumerate(order):
            await _issue(world, name, cve=f"CVE-2026-200{number}")
    else:
        await _issue(world, *order)
    exposed = set() if version == FIX else {second}
    await _check(world, exposed, {first, second} - exposed, _labels(first, second))


@pytest.mark.parametrize("order", [(OLD_A, NEW), (NEW, OLD_A)], ids=["former first", "shared first"])
@pytest.mark.parametrize("apart", [True, False], ids=["two issues", "one issue"])
async def test_the_shared_name_is_the_computer_the_case_names(
    world: World, order: tuple[str, str], apart: bool
) -> None:
    """The rule of #6596: the case names one of the two for certain, so the shared name is that one."""
    held = await _computer(world, OLD_A, FIX)
    await _computer(world, OLD_B, FIX)
    if apart:
        for number, name in enumerate(order):
            await _issue(world, name, cve=f"CVE-2026-200{number}")
    else:
        await _issue(world, *order)
    await _check(world, set(), {held}, {NEW})


async def test_the_shared_name_alone_stays_ambiguous(world: World) -> None:
    await _computer(world, OLD_A, FIX)
    await _computer(world, OLD_B, FIX)
    await _issue(world, NEW)
    (row,) = (await world.page())["assets"]
    assert row["ambiguous"] and row["inventory_matches"] == 2 and not row.get("asset_id")


async def test_the_ticket_of_the_signals_names_the_devices_of_the_page(world: World) -> None:
    """With no rendered issue at hand, the ticket reads the subjects of the signals."""
    first, second = await _computer(world, OLD_A, BELOW), await _computer(world, OLD_B, UNREAD)
    for number, name in enumerate((OLD_A, OLD_B)):
        await _issue(world, name, cve=f"CVE-2026-200{number}")
    for signal in (await world.session.scalars(select(CtemSignal))).all():
        signal.subject_kind, signal.subject_ref = "asset", signal.decision["reconcile"]["assets"][0]
    await world.session.commit()
    assert await _ticket(world, None) == _labels(first, second)


async def test_a_device_id_keeps_its_own_computer_beside_a_renamed_one(world: World) -> None:
    first, second = await _computer(world, OLD_A, FIX), await _computer(world, OLD_B, BELOW, DEVICE)
    await _issue(world, OLD_A)
    await world.join(DEVICE, NEW)
    await _check(world, {second}, {first}, _labels(first, second))
