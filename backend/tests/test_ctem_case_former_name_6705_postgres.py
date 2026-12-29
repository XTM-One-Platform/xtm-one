# SPDX-License-Identifier: Apache-2.0

"""#6705 on PostgreSQL: one name resolution for the page, the running versions, the marker and the closes.

A gate decision keeps the name a device had that day. The page finds the device again by the names of its source
records; so do the count, the "version not read" marker and the closes. A name several assets carry never lets a
case close, nor clears the marker, on some of them only.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import update

from app.models.ctem_case import CtemCase
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_versions as versions
from app.services import ctem_version_match as match
from app.services import ctem_version_missing as missing
from app.services.ctem.assets import inventory_rows
from app.services.ctem.assets.source_issue import SourceIssue
from tests.test_ctem_unaffected_close_hold_6661_postgres import _asset, _org
from tests.test_ctem_upgrade_case_one_device_list_6705_postgres import (
    BELOW,
    FIX,
    A,
    B,
    _case,
    _closes_at_opening,
    _device,
    _hops,
    _recomputed,
    _signal,
    _statements,
    _upgrade,
    session,
)

__all__ = ["session"]
pytestmark = pytest.mark.integration

#: The name device B had when the gate decided, and another name of one of the two assets named B.
FORMER, OTHER = "laptop-old", "laptop-b.corp.example"


async def _known_as(session: Any, org: uuid.UUID, asset_id: str, name: str) -> None:
    """A source record of the asset under *name*, a name the asset does not show."""
    session.add(
        OrganizationAssetRecord(
            organization_id=org,
            source="scanner",
            external_id=uuid.uuid4().hex,
            asset_id=uuid.UUID(asset_id),
            name=name,
            name_key=name.lower(),
        )
    )
    await session.flush()


async def _renamed(session: Any, version: str | None, *, kind: str = "upgrade") -> tuple[CtemCase, str, str]:
    """A case on A, on the fix, and on B, linked under its former name; ``(case, A, B)``."""
    org = await _org(session)
    a, b = await _device(session, org, A, FIX), await _device(session, org, B, version)
    await _known_as(session, org, b, FORMER)
    return await _of_kind(session, org, kind, FORMER), a, b


async def _shared(session: Any, *held: str | None, kind: str = "upgrade") -> tuple[CtemCase, str, list[str]]:
    """A case on A, on the fix, and on the name B, which one asset per version of *held* carries."""
    org = await _org(session)
    a = await _device(session, org, A, FIX)
    twins = []
    for number, version in enumerate(held):
        twins.append(await _device(session, org, f"twin-{number}", version))
        renamed = update(OrganizationAsset).where(OrganizationAsset.id == uuid.UUID(twins[-1]))
        await session.execute(renamed.values(name=B, name_key=B))
    return await _of_kind(session, org, kind, B), a, twins


async def _of_kind(session: Any, org: uuid.UUID, kind: str, linked: str) -> CtemCase:
    case = await _case(session, org, assets=[], primary_assets=_hops(linked))
    if kind == "patch":
        case.remediation_kind, case.fixed_version, case.fixed_versions = "patch", None, {"7-Zip": FIX}
        await session.flush()
    return case


async def _marker(session: Any, case: CtemCase, names: Sequence[str], **member: Any) -> list[str] | None:
    """The devices the marker names, as the list, the REST list and ``get_ctem_case`` settle it (one call)."""
    await session.commit()
    issue = SourceIssue(
        source="signal",
        external_id="s1",
        name="s1",
        cve="CVE-2026-1001",
        assets=tuple(names),
        products=("7-Zip",),
        **member,
    )
    marks = missing.marks_of([issue], [issue], products=["7-Zip"])
    row: dict[str, Any] = {"id": str(case.id), "remediation_kind": case.remediation_kind, missing.MARKS: marks}
    assert await match.reconcile_rows_unverified(session, [row], budget=30.0) == []
    named: list[str] | None = (row["version_missing"] or {}).get("devices")
    return named


@pytest.mark.parametrize("kind", ["upgrade", "patch"])
async def test_a_device_linked_under_its_former_name_is_counted(session: Any, kind: str) -> None:
    case, a, b = await _renamed(session, BELOW, kind=kind)
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a, b}
    assert (running["asset_count"], running["assets_on_fixed"], running["assets_below_fixed"]) == (2, 1, 1)
    assert "same_product_elsewhere" not in running


@pytest.mark.parametrize(("version", "closes"), [(BELOW, False), (FIX, True)], ids=["below the fix", "on the fix"])
async def test_a_renamed_device_decides_the_close_at_opening(session: Any, version: str, closes: bool) -> None:
    case, _a, _b = await _renamed(session, version)
    assert await _closes_at_opening(session, case) is closes


@pytest.mark.parametrize("kind", ["upgrade", "patch"])
async def test_a_renamed_device_decides_the_close_at_the_recompute(session: Any, kind: str) -> None:
    case, _a, b = await _renamed(session, BELOW, kind=kind)
    assert await _recomputed(session, case) == "new"
    await _upgrade(session, b)
    assert await _recomputed(session, case) == "resolved"


@pytest.mark.parametrize("kind", ["upgrade", "patch"])
@pytest.mark.parametrize(("version", "named"), [(BELOW, None), (None, [FORMER])], ids=["version held", "no version"])
async def test_the_marker_reads_a_renamed_device(
    session: Any, kind: str, version: str | None, named: list[str] | None
) -> None:
    case, _a, _b = await _renamed(session, version, kind=kind)
    assert await _marker(session, case, (A, FORMER)) == named


async def test_the_name_an_asset_shows_wins_over_a_former_name(session: Any) -> None:
    """Another computer shows that name today: the case is about it, as on the page."""
    org = await _org(session)
    a, b = await _device(session, org, A, FIX), await _device(session, org, B, BELOW)
    await _known_as(session, org, b, FORMER)
    today = await _device(session, org, FORMER, FIX)
    case = await _of_kind(session, org, "upgrade", FORMER)
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a, today}
    page = await case_assets.lookup_names(session, org, [FORMER])
    assert page is not None and page[0][FORMER]["asset_id"] == today


async def test_an_operating_system_case_counts_a_renamed_device(session: Any) -> None:
    """An OS is read in the grouped read."""
    org = await _org(session)
    ids = {}
    for name, build in ((A, "10.0.26200.9000"), (B, "10.0.26200.7000")):
        row = ("Microsoft", "Windows", build)
        ids[name] = str((await _asset(session, org, name, row, os_family="Windows", os_version=build)).id)
    await _known_as(session, org, ids[B], FORMER)
    case = await _of_kind(session, org, "upgrade", FORMER)
    case.product_label, case.fixed_version = "Microsoft Windows", "10.0.26200.8000"
    await session.flush()
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == set(ids.values())
    assert await _closes_at_opening(session, case) is False


@pytest.mark.parametrize("kind", ["upgrade", "patch"])
@pytest.mark.parametrize("held", [(FIX, BELOW), (FIX, None)], ids=["one below", "one not read"])
async def test_a_shared_name_never_closes_a_case_on_some_of_its_assets(
    session: Any, kind: str, held: tuple[str | None, ...]
) -> None:
    case, a, twins = await _shared(session, *held, kind=kind)
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a, *(t for t, v in zip(twins, held, strict=True) if v)}
    assert versions.all_on_fixed(running) is False
    assert await _recomputed(session, case) == "new"


async def test_a_shared_name_read_in_part_proves_nothing(session: Any) -> None:
    case, _a, _twins = await _shared(session, FIX, None)
    assert await _closes_at_opening(session, case) is False
    running = await versions.for_case(session, case, with_devices=True)
    # #2047: no issue leaves the case over a version nobody read.
    assert versions.every_running_version(running) == (FIX, inventory_rows.UNKNOWN)
    served = versions.without_devices(running)
    assert served is not None and served[versions.SHARED_NAME_UNREAD] is True and "versions_elsewhere" not in served
    assert match._fixed_comparison(served, True) is None


async def test_a_shared_name_all_on_the_fix_closes(session: Any) -> None:
    case, _a, _twins = await _shared(session, FIX, FIX)
    running = await versions.for_case(session, case)
    assert running is not None and versions.SHARED_NAME_UNREAD not in running
    assert await _closes_at_opening(session, case) is True


@pytest.mark.parametrize("known", [False, True], ids=["name alone", "with a device id the inventory does not hold"])
async def test_a_shared_name_the_case_settles_is_one_device(session: Any, known: bool) -> None:
    """Another name of the case is one of the two assets alone; an unknown device id is never settled (#6688)."""
    case, _a, twins = await _shared(session, FIX, None)
    await _known_as(session, case.organization_id, twins[0], OTHER)
    await _signal(session, case, assets=[], primary_assets=_hops(OTHER))
    if known:
        await _signal(session, case, evidence={"cve": "CVE-2026-1001", "device_id": "edr-gone"}, assets=[B])
    assert await _closes_at_opening(session, case) is not known


@pytest.mark.parametrize(
    ("held", "named"), [((BELOW, FIX), None), ((BELOW, None), [B])], ids=["all read", "one not read"]
)
async def test_the_marker_of_a_shared_name(session: Any, held: tuple[str | None, ...], named: list[str] | None) -> None:
    case, _a, _twins = await _shared(session, *held)
    assert await _marker(session, case, (A, B)) == named


async def test_the_marker_reads_the_asset_a_shared_name_was_settled_on(session: Any) -> None:
    case, _a, twins = await _shared(session, BELOW, None)
    await _known_as(session, case.organization_id, twins[0], OTHER)
    assert await _marker(session, case, (B,), asset_aliases=((B, (OTHER,)),)) is None
    # The device a source names by an id the inventory does not hold is none of the two.
    assert await _marker(session, case, (B,), asset_aliases=((B, (OTHER,)),), device_id="edr-gone") == [B]


async def test_source_records_that_cannot_be_read_never_close_a_case(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _a, _b = await _renamed(session, FIX)
    assert versions.all_on_fixed(await versions.for_case(session, case)) is True

    async def unread(*_a: Any, strict: bool = False, **_k: Any) -> dict[str, Any]:
        if strict:
            raise RuntimeError("the source records cannot be read")
        return {}

    monkeypatch.setattr(case_assets, "_record_candidates", unread)
    assert await versions.for_case(session, case) is None
    assert await _closes_at_opening(session, case) is False


async def test_only_a_name_no_asset_shows_costs_more_statements(session: Any) -> None:
    """#6247: the names the assets show are found in one read; a former name takes two more."""
    org = await _org(session)
    await _device(session, org, A, FIX)
    b = await _device(session, org, B, BELOW)
    await _known_as(session, org, b, FORMER)
    counts = []
    for name in (B, FORMER):
        with _statements(session) as seen:
            await versions._read_scope_ids(session, org, [A, name])
        counts.append(sum(s.lstrip().upper().startswith("SELECT") for s in seen))
    assert counts == [1, 3]
