# SPDX-License-Identifier: Apache-2.0

"""#6723 on PostgreSQL: the mark a sync leaves on the records its source stopped returning, the date of a Windows
build, and the case page and the close pass judging an old reading alike.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.assets import inventory_rows
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from app.services.inventory import platform_import as imp
from tests.test_asset_identity_replaced_edr_record_6627_postgres import _organization
from tests.test_ctem_unaffected_close_hold_6661_postgres import _case, _settle

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
BELOW, ON_FIX = "10.0.26200.7000", "10.0.26200.9000"
WINDOWS: dict[str, Any] = {
    "product_label": "windows_11",
    "fixed_versions": {"Windows 11 Version 25H2": "10.0.26200.8000"},
}


def _at(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _host(external_id: str, name: str, seen: float, build: str = BELOW, source: str = "intune", **keys: Any) -> Any:
    from app.services.organization.profile import AssetEntry

    row = {
        "source": source,
        "external_id": external_id,
        "name": name,
        "category": "host",
        "os_family": "Windows",
        "os_version": build,
        "last_seen": _at(seen).isoformat(),
        **keys,
    }
    return AssetEntry.model_validate(row)


async def _sync(session: Any, sync_id: str, *hosts: Any, source: str = "intune", truncated: bool = False) -> int:
    """One read of *source* by the sync *sync_id*, planned and applied as a run does; how many records it marked."""
    read = imp.ReadResult(rows=list(hosts), total=len(hosts), truncated=truncated)
    plan = await imp._plan_on_records(
        session, "assets", source, read, remove_gone=False, excluded_ids=None, sync_id=sync_id
    )
    assert plan is not None
    if plan.has_writes:
        await imp.apply_record_import(session, plan, actor=f"sync:{sync_id}" if sync_id else "import")
    await session.commit()
    return plan.newly_missing


async def _marks(session: Any) -> dict[str, datetime | None]:
    rows = await session.execute(select(OrganizationAssetRecord.external_id, OrganizationAssetRecord.missing_since))
    return {external_id: at for external_id, at in rows.all()}


async def _table(session: Any, case: Any, *members: str) -> dict[str, Any]:
    affected = await asset_table.affected_for_case(session, case, {"issues": [{"assets": list(members), "open": True}]})
    table: dict[str, Any] = (await asset_table.read(session, case, affected))["asset_table"]
    return table


async def test_a_sync_marks_its_own_records_once_and_the_next_read_clears_them() -> None:
    async with _organization() as (sessions, _org), sessions() as session:
        one, two, by_hand = _host("a", "lap-a", 1), _host("b", "lap-b", 1), _host("c", "lap-c", 1)
        kept = _host("d", "lap-d", 1)
        await _sync(session, "s1", one, kept)
        await _sync(session, "s2", two)
        await _sync(session, "", by_hand)
        # Two syncs of one source never mark each other's records, nor one no sync wrote.
        assert await _sync(session, "s1", one, kept) == 0 and await _sync(session, "s2", two) == 0
        assert set((await _marks(session)).values()) == {None}
        # A read that is not complete marks nothing.
        assert await _sync(session, "s1", kept, truncated=True) == 0

        before = (await session.execute(select(OrganizationAssetRecord).filter_by(external_id="a"))).scalar_one()
        version = before.row_version
        assert await _sync(session, "s1", kept) == 1
        marks = await _marks(session)
        first = marks["a"]
        assert first is not None and {k for k, at in marks.items() if at} == {"a"}
        # The first date is kept, and the mark is no edit of the record.
        assert await _sync(session, "s1", kept) == 0 and (await _marks(session))["a"] == first
        await session.refresh(before)
        assert before.row_version == version

        assert await _sync(session, "s1", one, kept) == 0
        assert (await _marks(session))["a"] is None


async def test_the_mark_survives_the_merge_of_its_asset() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("a", "lap-a", 40), _host("d", "lap-d", 1))
        await _sync(session, "s9", _host("e", "lap-other", 1, source="defender"), source="defender")
        await _sync(session, "s1", _host("d", "lap-d", 1))
        at = (await _marks(session))["a"]
        refs = [{"source": "intune", "external_id": "a"}, {"source": "defender", "external_id": "e"}]
        await store.record_decision(session, org, kind="merge", records=refs)
        await records.rebuild_from_records(session, org)
        await session.commit()
        assert at is not None and (await _marks(session))["a"] == at


async def test_the_date_of_a_build_is_its_own_record_s() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("new", "lap-a", 3, ON_FIX), _host("old", "lap-a2", 50, BELOW))
        refs = [{"source": "intune", "external_id": e} for e in ("new", "old")]
        await store.record_decision(session, org, kind="merge", records=refs)
        await session.commit()
        asset = (await session.execute(select(OrganizationAsset))).scalar_one()
        given = asset.fields["os_version"]
        read = await inventory_rows.read_os_assets(session, org, "Windows")
        assert len(read) == 1 and read[0]["os_version"] == given["value"]
        assert read[0]["seen_at"] == (_at(3) if given["external_id"] == "new" else _at(50))


async def _scene(session: Any, org: uuid.UUID, *members: str) -> Any:
    """A Windows case whose member ``ws-1`` is on the fix, and four laptops the inventory adds below it."""
    fixed = _host("ws", "ws-1", 0.1, ON_FIX)
    await _sync(
        session,
        "s1",
        fixed,
        _host("gone", "lap-gone", 45),
        _host("seen", "lap-seen", 45, serial="SER-9"),
        _host("quiet", "lap-quiet", 45),
    )
    await _sync(session, "s9", _host("d-seen", "lap-seen", 1, "", source="defender", serial="SER-9"), source="defender")
    # The complete read that no longer returns two of them.
    assert await _sync(session, "s1", fixed, _host("quiet", "lap-quiet", 45)) == 2
    return await _case(session, org, "ws-1", *members, **WINDOWS)


async def test_the_page_and_the_close_pass_judge_an_old_reading_alike() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        case = await _scene(session, org)
        table = await _table(session, case, "ws-1")
        rows = {r["name"]: r for r in table["rows"]}
        assert {n: r["state"] for n, r in rows.items()} == {
            "ws-1": "fixed",
            "lap-gone": "old_reading",
            "lap-seen": "old_reading",
            "lap-quiet": "old_reading",
        }
        holds = {n: r["old_reading"]["holds_close"] for n, r in rows.items() if r["old_reading"]}
        assert holds == {"lap-gone": False, "lap-seen": True, "lap-quiet": True}
        assert rows["lap-seen"]["old_reading"]["seen_since"]["source"] == "defender"
        assert rows["lap-quiet"]["old_reading"]["missing_since"] is None
        assert rows["lap-gone"]["reading_at"][:10] == _at(45).date().isoformat()
        # #6724: the two the close waits for are not on the case, so the line counts them apart.
        assert table["closing"]["closable"] is False and table["closing"]["added_holding"] == 2
        assert table["closing"]["old_reading"] == {"holding": 0, "released": 1, "stale_after_days": 14}
        assert (table["total"], table["added"]["total"]) == (1, 3)
        assert await _settle(session, case, NOW) is False and case.state == "waiting_decision"

        # Both that can still be read come back on the fix: the third holds nothing.
        await _sync(
            session,
            "s1",
            _host("ws", "ws-1", 0.1, ON_FIX),
            _host("seen", "lap-seen", 0.1, ON_FIX, serial="SER-9"),
            _host("quiet", "lap-quiet", 0.1, ON_FIX),
        )
        table = await _table(session, case, "ws-1")
        assert table["closing"]["closable"] is True
        assert table["closing"]["old_reading"] == {"holding": 0, "released": 1, "stale_after_days": 14}
        assert await _settle(session, case, NOW) is True and case.resolution_kind == close.RESOLUTION


async def test_a_windows_build_dates_the_reading_of_its_product() -> None:
    """``products_read_at`` is what tells a newer reading from an older retest: a dated build sets it."""
    async with _organization() as (sessions, org), sessions() as session:
        case = await _scene(session, org)
        signals = list((await session.execute(select(CtemSignal).filter_by(case_id=case.id))).scalars())
        rows = {r["name"]: r for r in await close.read_case_rows(session, case, signals)}
        for name, days in {"lap-gone": 45, "lap-quiet": 45}.items():
            assert str(rows[name]["products_read_at"])[:10] == _at(days).date().isoformat()


async def test_a_build_at_the_fix_read_since_an_older_check_is_fixed() -> None:
    """#6763 stopped lending the build another product's date: undated, the row said nothing told which was newer."""
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("ws", "ws-1", 0.1, ON_FIX))
        case = await _case(session, org, "ws-1", **WINDOWS)
        read = {"asset": "ws-1", "product": "Windows 11 Version 25H2", "version": BELOW}
        check = {"provider": "scan", "ref": "r1", "result": "failed", "conclusive": True, "evidence_type": "exposure"}
        case.validations = [{**check, "at": _at(5).isoformat(), "running_versions": [read]}]
        await session.commit()
        (row,) = (await _table(session, case, "ws-1"))["rows"]
        assert row["state"] == "fixed"
        assert row["reading_at"][:10] == _at(0.1).date().isoformat()


@pytest.mark.parametrize(("seen", "state"), [(0.1, "exposed"), (20, "old_reading")])
async def test_a_build_below_the_fix_read_since_its_finding_closed_is_never_fixed(seen: float, state: str) -> None:
    """An undated build is never newer than a dated source: the closed finding made the row read fixed."""
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("ws", "ws-1", seen))
        case = await _case(session, org, "ws-1", **WINDOWS)
        signal = (await session.execute(select(CtemSignal).filter_by(case_id=case.id))).scalar_one()
        signal.source_provider, signal.source_external_id = "defender", "f1"
        session.add(
            ExposureFinding(
                organization_id=org,
                source_provider="defender",
                asset_key="ws-1",
                main_value="ws-1",
                finding_key="CVE-2026-1001",
                kind="vulnerability",
                software_vendor="microsoft",
                software_product="windows_11",
                external_id="f1",
                state="fixed",
                first_seen_at=_at(60),
                last_seen_at=_at(41),
                fixed_at=_at(40),
            )
        )
        await session.commit()
        (row,) = (await _table(session, case, "ws-1"))["rows"]
        assert [s["state"] for s in row["sources"]] == ["fixed"], "the closed finding is on the row"
        assert row["state"] == state


async def test_a_marked_device_a_signal_names_holds_when_the_live_issues_no_longer_list_it() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        case = await _scene(session, org, "lap-gone")
        rows = {r["name"]: r for r in (await _table(session, case, "ws-1"))["rows"]}
        assert rows["lap-gone"]["joined"] is True and rows["lap-gone"]["old_reading"]["holds_close"] is True


async def test_a_marked_device_an_issue_names_waits_for_a_person() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        case = await _scene(session, org, "lap-gone")
        rows = {r["name"]: r for r in (await _table(session, case, "ws-1", "lap-gone"))["rows"]}
        assert rows["lap-gone"]["state"] == "old_reading" and rows["lap-gone"]["old_reading"]["holds_close"] is True
        await _sync(
            session,
            "s1",
            _host("ws", "ws-1", 0.1, ON_FIX),
            _host("seen", "lap-seen", 0.1, ON_FIX, serial="SER-9"),
            _host("quiet", "lap-quiet", 0.1, ON_FIX),
        )
        assert await _settle(session, case, NOW) is False and case.state == "waiting_decision"
