# SPDX-License-Identifier: Apache-2.0

"""#6772 on PostgreSQL: a patch case member with no software listed, for the page, the ticket and the close pass."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSoftware
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import product_fix_repair
from app.services.ctem.repairs import unaffected_close_repair as repair
from tests.test_ctem_unaffected_close_hold_6661_postgres import (
    NOW,
    READ_SINCE,
    _asset,
    _case,
    _database,
    _org,
    _page,
    _settle,
)

pytestmark = pytest.mark.integration

OTHER = ("example", "viewer", "1.0")
#: A product no asset runs, on a case that names it as the inventory would.
EDITOR: dict[str, Any] = {"product_label": "example editor", "fixed_versions": {"example editor": "2.0"}}
#: A case about an operating system alone.
SYSTEM: dict[str, Any] = {"product_label": "macOS", "fixed_versions": {"macOS": "26.2"}}


async def _member(
    session: Any, *software: tuple[str, str, str], case: dict[str, Any], at: datetime = READ_SINCE, **os: Any
) -> Any:
    org_id = await _org(session)
    await _asset(session, org_id, "host-1", *software, at=at, **os)
    return await _case(session, org_id, "host-1", **case)


async def test_no_software_listed_is_affected_for_the_page_the_ticket_and_the_close_pass() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, case=EDITOR)
        row = (await _page(session, case, "host-1"))["host-1"]
        assert (row["affected"], row["unread_reason"]) == (True, versions.NO_SOFTWARE_LISTED)
        assert "apart_reason" not in row
        scope = await versions.ticket_scope(session, case, [{"assets": ["host-1"], "open": True}])
        assert scope is not None and (scope["names"], scope["unread"]) == (["host-1"], ["host-1"])
        assert await _settle(session, case) is False
        assert case.state == "waiting_decision"
        rendered = {"issues": [{"assets": ["host-1"], "open": True}]}
        affected = await asset_table.affected_for_case(session, case, rendered)
        read = await asset_table.read(session, case, affected=affected)
        (served,) = read["asset_table"]["rows"]
        assert (served["state"], served["state_reason"]) == ("no_data", asset_table.NO_SOFTWARE_REASON)


@pytest.mark.parametrize("dated", [True, False], ids=["dated", "undated"])
async def test_software_listed_without_the_product_is_set_apart_and_closes(dated: bool) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, OTHER, case=EDITOR)
        if not dated:
            await session.execute(update(OrganizationAssetSoftware).values(last_seen_at=None))
        row = (await _page(session, case, "host-1"))["host-1"]
        assert (row["affected"], row["apart_reason"]) == (False, versions.APART_PRODUCT_NOT_SEEN)
        assert await _settle(session, case) is True
        assert case.resolution_kind == close.RESOLUTION


async def test_one_member_with_no_software_listed_keeps_the_case_open() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "host-1", OTHER)
        await _asset(session, org_id, "host-2")
        case = await _case(session, org_id, "host-1", "host-2", **EDITOR)
        rows = await _page(session, case, "host-1", "host-2")
        assert {n: r["affected"] for n, r in rows.items()} == {"host-1": False, "host-2": True}
        assert await _settle(session, case) is False


async def test_a_silent_device_with_no_software_listed_is_stale() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, case=EDITOR, at=NOW - timedelta(days=90))
        signal = (await session.execute(select(CtemSignal))).scalar_one()
        signal.observed_at = signal.first_seen_at = signal.last_seen_at = NOW - timedelta(days=90)
        verdicts = await close.decide_case(session, case, [signal], now=NOW, stale_days=30)
        assert [v.verdict for v in verdicts] == [close.STALE], verdicts


@pytest.mark.parametrize(
    ("os", "closes"),
    [
        pytest.param({"os_family": "macOS", "os_version": "26.2"}, True, id="on-the-fix"),
        pytest.param({"os_family": "macOS", "os_version": "26.1"}, False, id="below-the-fix"),
        pytest.param({"os_family": "Windows"}, True, id="another-system"),
        pytest.param({"os_family": "unknown"}, False, id="system-unknown"),
        pytest.param({}, False, id="system-not-read"),
    ],
)
async def test_an_operating_system_case_reads_the_system_not_the_software_list(
    os: dict[str, Any], closes: bool
) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, case=SYSTEM, **os)
        assert await _settle(session, case) is closes


@pytest.mark.parametrize(("software", "noted"), [((), None), ((OTHER,), "host-1")], ids=["none-listed", "listed"])
async def test_the_history_names_no_member_with_no_software_listed_as_set_apart(
    software: tuple[tuple[str, str, str], ...], noted: str | None
) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, *software, case=EDITOR)
        signal = (await session.execute(select(CtemSignal))).scalar_one()
        signal.subject_kind, signal.subject_ref = "asset", "host-1"
        await product_fix_repair._record_set_apart(session, case, [signal], now=NOW)
        await session.flush()
        query = select(CtemCaseEvent.to_value).where(CtemCaseEvent.reason == product_fix_repair.SET_APART_REASON)
        assert (await session.execute(query)).scalar_one_or_none() == noted


async def test_the_upgrade_repair_does_not_reopen_a_case_closed_on_such_a_device() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _member(session, OTHER, case=EDITOR)
        assert await _settle(session, case) is True
        # As a case closed before this rule: its one member has no software listed.
        for row in (await session.execute(select(OrganizationAssetSoftware))).scalars():
            await session.delete(row)
        await session.commit()
        reopened, read, _last = await repair.reopen_wrong_unaffected_closes(session, now=NOW + timedelta(hours=1))
        assert (reopened, read) == (0, 1) and case.state == "resolved"


async def test_the_software_of_another_organization_says_nothing() -> None:
    from app.services.ctem.assets.case_gate_products import with_software_listed

    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        asset = await _asset(session, org_id, "host-1", OTHER)
        assert await with_software_listed(session, org_id, [str(asset.id)]) == {str(asset.id)}
        assert await with_software_listed(session, uuid.uuid4(), [str(asset.id)]) == set()
        assert await with_software_listed(session, org_id, []) == set()
