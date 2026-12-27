# SPDX-License-Identifier: Apache-2.0

"""#5204 on a real database: exposure findings carry their inventory asset.

A read links each finding to its canonical asset at record time (by the source
reference, else by name or identity key through the inventory identifier index);
the hourly pass links the rows never tried (the backfill) and unlinks the ones
whose asset left the inventory; the retention deletes only the unlinked findings
whose link was resolved; the asset and asset group reads page, sort, count and
stay inside the organization.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetGroupMember, OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services import exposure_finding_assets as links
from app.services import exposure_findings as ef
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findasset5204", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _asset(name: str, external_id: str) -> dict[str, Any]:
    return {"name": name, "category": "host", "source": "openaev", "external_id": external_id}


async def _primary(session: AsyncSession, assets: list[dict[str, Any]]) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": assets}, source="api")
    )
    await session.flush()
    assert await store.ensure_built(session) == org.id
    await session.commit()
    return org.id


async def _asset_id(session: AsyncSession, org: uuid.UUID, name: str) -> uuid.UUID:
    return (
        await session.execute(
            select(OrganizationAsset.id).where(OrganizationAsset.organization_id == org, OrganizationAsset.name == name)
        )
    ).scalar_one()


def _row(asset_key: str, cve: str, *, identity: tuple[str, ...] = (), severity: str = "high") -> ef.FindingRow:
    return ef.FindingRow(
        asset_key=asset_key, finding_key=cve, kind="vulnerability", severity=severity, identity_keys=identity
    )


async def _record(session: AsyncSession, org: uuid.UUID, provider: str, rows: dict[str, list[ef.FindingRow]]) -> None:
    done = await ef.record(
        session, organization_id=org, provider=provider, source_kind="sync", integration_id="int-1", rows=rows, now=AT
    )
    assert done.errors == 0
    await session.commit()


async def _links(session: AsyncSession, org: uuid.UUID) -> dict[str, tuple[uuid.UUID | None, bool]]:
    rows = (
        await session.execute(
            select(ExposureFinding.finding_key, ExposureFinding.asset_id, ExposureFinding.asset_linked_at).where(
                ExposureFinding.organization_id == org
            )
        )
    ).all()
    return {key: (asset_id, linked_at is not None) for key, asset_id, linked_at in rows}


async def test_a_read_links_by_reference_and_by_name_and_leaves_an_unknown_asset_unlinked() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [_asset("srv-1", "a1"), _asset("srv-2", "a2")])
        await _record(session, org, "openaev", {"a2": [_row("a2", "CVE-2026-0002")]})
        await _record(
            session,
            org,
            "tenable",
            {
                "scanner-77": [_row("scanner-77", "CVE-2026-0001", identity=("srv-1",))],
                "nowhere": [_row("nowhere", "CVE-2026-0009")],
            },
        )
        got = await _links(session, org)
        srv1, srv2 = await _asset_id(session, org, "srv-1"), await _asset_id(session, org, "srv-2")
    assert got["CVE-2026-0002"] == (srv2, True)
    assert got["CVE-2026-0001"] == (srv1, True)
    assert got["CVE-2026-0009"] == (None, True)


async def test_retention_keeps_linked_and_untried_findings_and_deletes_the_unlinked_ones() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [_asset("srv-1", "a1")])
        await _record(
            session,
            org,
            "tenable",
            {
                "srv-1": [_row("srv-1", "CVE-2026-0001")],
                "nowhere": [_row("nowhere", "CVE-2026-0009")],
            },
        )
        # A row of before #5204: never tried by the linker.
        session.add(
            ExposureFinding(
                organization_id=org,
                source_provider="tenable",
                integration_id="int-1",
                asset_key="legacy",
                finding_key="CVE-2026-0007",
                kind="vulnerability",
                first_seen_at=AT,
                last_seen_at=AT,
            )
        )
        await session.commit()
        gone = await ef.expire_unused(session, days=30, now=AT + timedelta(days=40))
        await session.commit()
        left = set(await _links(session, org))
    assert gone == 1
    assert left == {"CVE-2026-0001", "CVE-2026-0007"}


async def test_the_hourly_pass_backfills_then_unlinks_a_deleted_asset_which_then_expires() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [_asset("srv-1", "a1")])
        session.add(
            ExposureFinding(
                organization_id=org,
                source_provider="tenable",
                integration_id="int-1",
                asset_key="srv-1",
                finding_key="CVE-2026-0001",
                kind="vulnerability",
                first_seen_at=AT,
                last_seen_at=AT,
            )
        )
        await session.commit()
        # Backfill: the row of before #5204 gets its asset.
        assert await links.link_pending(session, now=AT) == 1
        await session.commit()
        srv1 = await _asset_id(session, org, "srv-1")
        assert (await _links(session, org))["CVE-2026-0001"] == (srv1, True)
        # Linked: kept past the retention.
        assert await ef.expire_unused(session, days=30, now=AT + timedelta(days=40)) == 0
        # The asset leaves the inventory: the pass unlinks the finding, which then falls under the 30-day rule.
        await session.execute(
            update(OrganizationAssetRecord).where(OrganizationAssetRecord.organization_id == org).values(asset_id=None)
        )
        await session.execute(delete(OrganizationAsset).where(OrganizationAsset.id == srv1))
        await session.commit()
        assert await links.link_pending(session, now=AT + timedelta(days=39)) == 1
        await session.commit()
        assert (await _links(session, org))["CVE-2026-0001"] == (None, True)
        assert await ef.expire_unused(session, days=30, now=AT + timedelta(days=40)) == 1


async def test_the_asset_and_group_reads_page_sort_count_and_stay_in_the_organization() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [_asset("srv-1", "a1"), _asset("srv-2", "a2"), _asset("srv-3", "a3")])
        await _record(
            session,
            org,
            "tenable",
            {
                "srv-1": [
                    _row("srv-1", f"CVE-2026-000{i}", severity=s) for i, s in enumerate(["low", "critical", "high"])
                ],
                "srv-2": [_row("srv-2", "CVE-2026-0100")],
                "srv-3": [_row("srv-3", "CVE-2026-0300")],
            },
        )
        srv1 = await _asset_id(session, org, "srv-1")
        await session.execute(
            update(ExposureFinding)
            .where(ExposureFinding.finding_key == "CVE-2026-0000")
            .values(state="fixed", fixed_at=AT)
        )
        # Another organization's finding pointing at the same asset id is never read.
        other = Organization(id=uuid.uuid4(), name="B", role="tracked", relationship="partner")
        session.add(other)
        await session.flush()
        session.add(
            ExposureFinding(
                organization_id=other.id,
                source_provider="tenable",
                asset_key="srv-1",
                finding_key="CVE-2026-9999",
                kind="vulnerability",
                asset_id=srv1,
                asset_linked_at=AT,
            )
        )
        await session.commit()

        page = await links.list_for_assets(session, org, srv1, limit=2)
        assert page["total"] == 3 and page["counts"] == {"open": 2, "fixed": 1, "ignored": 0, "deleted": 0}
        assert [f["state"] for f in page["items"]] == ["open", "open"]
        assert all(f["asset_name"] == "srv-1" for f in page["items"])
        second = await links.list_for_assets(session, org, srv1, limit=2, offset=2)
        assert [f["finding_key"] for f in second["items"]] == ["CVE-2026-0000"]
        by_severity = await links.list_for_assets(session, org, srv1, sort="severity", order="asc")
        assert [f["severity"] for f in by_severity["items"]] == ["critical", "high", "low"]
        only_open = await links.list_for_assets(session, org, srv1, states=["open"])
        assert only_open["total"] == 2 and only_open["counts"] == {"open": 2, "fixed": 1, "ignored": 0, "deleted": 0}
        # #5284: the Kind and Severity filters narrow the page, its total and the state counts alike.
        critical = await links.list_for_assets(session, org, srv1, severities=["critical"])
        assert [f["finding_key"] for f in critical["items"]] == ["CVE-2026-0001"]
        assert critical["total"] == 1 and critical["counts"] == {"open": 1, "fixed": 0, "ignored": 0, "deleted": 0}
        no_secret = await links.list_for_assets(session, org, srv1, kinds=["secret"])
        assert no_secret["total"] == 0 and no_secret["items"] == []
        vulns = await links.list_for_assets(session, org, srv1, kinds=["vulnerability"], severities=["high", "low"])
        assert vulns["total"] == 2

        await records.write_rows(
            session,
            org,
            "asset_groups",
            [{"name": "Servers", "source": "openaev", "external_id": "g1"}],
            origin="sync:s-1",
            actor="sync:s-1",
        )
        await session.flush()
        group = uuid.UUID(next(g for g in await records.groups_out(session, org) if g["external_id"] == "g1")["id"])
        for external_id in ("a1", "a2"):
            record_id = (
                await session.execute(
                    select(OrganizationAssetRecord.id).where(
                        OrganizationAssetRecord.organization_id == org,
                        OrganizationAssetRecord.external_id == external_id,
                    )
                )
            ).scalar_one()
            session.add(OrganizationAssetGroupMember(group_id=group, record_id=record_id, source="manual"))
        await session.commit()
        grouped = await links.list_for_assets(session, org, store.assets_in_groups(org, [group]), limit=25)
        # #6858: one finding in each state sorts in the order the filter lists them.
        for key, ended in (("CVE-2026-0001", "ignored"), ("CVE-2026-0002", "deleted")):
            await session.execute(
                update(ExposureFinding).where(ExposureFinding.finding_key == key).values(state=ended, fixed_at=AT)
            )
        await session.commit()
        lifecycle = ["open", "ignored", "deleted", "fixed"]
        for order, expected in (("asc", lifecycle), ("desc", lifecycle[::-1])):
            assets = store.assets_in_groups(org, [group])
            by_state = await links.list_for_assets(session, org, assets, sort="state", order=order)
            assert [f["state"] for f in by_state["items"]] == expected
            assert by_state["counts"] == dict.fromkeys(lifecycle, 1)
    assert grouped["total"] == 4 and grouped["counts"] == {"open": 3, "fixed": 1, "ignored": 0, "deleted": 0}
    assert {f["asset_name"] for f in grouped["items"]} == {"srv-1", "srv-2"}


async def test_the_finding_column_sorts_and_searches_on_the_value_it_shows() -> None:
    """#5245: ``:22`` before ``:443``, a CVE by its id, never in the hidden key's order (``id:``, ``check:``)."""

    def port(n: str, value: str) -> ef.FindingRow:
        return ef.FindingRow(
            asset_key="srv-1", finding_key=f"id:000{n}", kind="exposure", title=f"PORTSCAN {value} on srv-1"
        )

    async with _database() as sessions, sessions() as session:
        org = await _primary(session, [_asset("srv-1", "a1")])
        await _record(
            session,
            org,
            "openaev",
            {
                "srv-1": [
                    port("1", "10.0.0.1:443 (http)"),
                    port("2", "10.0.0.1:22 (ssh)"),
                    ef.FindingRow(asset_key="srv-1", finding_key="check:zz", kind="misconfiguration", title="Admin UI"),
                ]
            },
        )
        srv1 = await _asset_id(session, org, "srv-1")
        page = await links.list_for_assets(session, org, srv1, sort="finding", order="asc")
        found = await links.list_for_assets(session, org, srv1, q=":22 (ssh")
    assert [f["main_value"] for f in page["items"]] == ["10.0.0.1:22 (ssh)", "10.0.0.1:443 (http)", "Admin UI"]
    assert [f["main_value"] for f in found["items"]] == ["10.0.0.1:22 (ssh)"]
