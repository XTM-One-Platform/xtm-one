# SPDX-License-Identifier: Apache-2.0

"""#6303 on PostgreSQL: a patch case reads the inventory rows of all its products together.

A case of many products read them one after the other, once for the running versions and once more for the
affected assets, so its page took seconds. The number of statements no longer follows the number of products,
and each product still gets the rows its own read answers.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware, OrganizationAssetSource
from app.services.ctem.assets import case_plan_reads as plan_reads
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows, running_reads
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.inventory import software_store
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
WINDOWS = {
    "Windows 11 Version 24H2": "10.0.26100.7000",
    "Windows 11 Version 25H2": "10.0.26200.7000",
    "Windows Server 2025": "10.0.26100.7000",
    "Windows 10 Version 22H2": "10.0.19045.6000",
}
#: Overlapping names on purpose: a row of ``Google Chrome`` or of ``Contoso Agent`` answers more than one label.
PRODUCTS = {
    "Google Chrome": "157.0",
    "Chrome": "157.0",
    "Contoso Agent": "4.0",
    "Agent": "9.0",
    "Mozilla Firefox": "140.0",
    "Not Installed Anywhere": "1.0",
}


@pytest.fixture(autouse=True)
def _alone() -> Iterator[None]:
    software_store.invalidate_matcher_cache()
    yield
    software_store.invalidate_matcher_cache()


@asynccontextmanager
async def _database() -> AsyncIterator[ScratchDatabase]:
    async with scratch_database("ctemplanreads6303", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


async def _asset(session: Any, org_id: uuid.UUID, name: str, build: str, *software: tuple[str, str, str, int]) -> None:
    """A Windows asset on *build* with its ``(vendor, product, version, days since it was read)`` rows."""
    asset = OrganizationAsset(
        organization_id=org_id,
        canonical_key=name,
        name=name,
        name_key=name,
        fields={k: {"value": v, "source": "edr"} for k, v in {"os_family": "Windows", "os_version": build}.items()},
    )
    session.add(asset)
    await session.flush()
    session.add(
        OrganizationAssetSource(
            organization_id=org_id, asset_id=asset.id, source="edr", external_id=name, last_seen_at=NOW
        )
    )
    session.add_all(
        OrganizationAssetSoftware(
            organization_id=org_id,
            asset_id=asset.id,
            vendor=vendor,
            vendor_key=vendor.lower(),
            product=product,
            product_key=product.lower(),
            version=version,
            sources=["edr"],
            last_seen_at=NOW - timedelta(days=days),
        )
        for vendor, product, version, days in software
    )


async def _world(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary")
    session.add(org)
    await session.flush()
    await _asset(
        session,
        org.id,
        "laptop-1",
        "10.0.26100.6000",
        ("Google", "Google Chrome", "150.0", 0),
        ("Google", "Google Chrome", "149.0", 3),
        ("Contoso", "Agent", "3.0", 0),
        ("Zip", "Zipper", "1.0", 0),
    )
    await _asset(session, org.id, "laptop-2", "10.0.26200.7100", ("Mozilla", "Firefox", "141.0", 0))
    await _asset(
        session, org.id, "server-1", "10.0.19045.5000", ("Microsoft", "Windows 10 Version 22H2", "10.0.19045.5000", 0)
    )
    await _asset(session, org.id, "outside", "10.0.26100.7000", ("Google", "Chrome", "158.0", 0))
    return org.id


async def _case(session: Any, org_id: uuid.UUID, fixes: dict[str, str]) -> CtemCase:
    """A patch case on three assets, on which its scope gate verified two products its fix map does not name."""
    case = CtemCase(
        organization_id=org_id,
        vertical="cyber",
        title="Many products",
        remediation_kind="patch",
        fixed_versions=fixes,
        state="analyzing",
        state_since=NOW,
    )
    session.add(case)
    await session.flush()
    hops = [
        {"asset": "laptop-1", "software": s, "version_verified": True, "version_basis": "range"}
        for s in ("Zipper", "Absent Tool")
    ]
    signal = CtemSignal(
        organization_id=org_id,
        case_id=case.id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1001",
        dedupe_key=uuid.uuid4().hex,
        evidence={},
        state="case_opened",
        decision={
            "decided_at": NOW.isoformat(),
            "reconcile": {"assets": ["laptop-1", "laptop-2", "server-1"], "primary_assets": hops},
        },
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=NOW,
        last_seen_at=NOW,
        seen_count=1,
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.commit()
    return case


@contextmanager
def _inventory_reads(engine: AsyncEngine) -> Iterator[list[str]]:
    """The statements that read the inventory's assets or software."""
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if re.search(r"\b(?:FROM|JOIN) (?:organization_assets|organization_asset_software)\b", statement):
            seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def _read(session: Any, case: CtemCase) -> tuple[Any, Any]:
    issues = [{"assets": ["laptop-1", "laptop-2", "server-1"], "open": True}]
    running = await versions.patch_versions(session, case, with_devices=True)
    return running, await asset_table.affected_for_case(session, case, {"issues": issues})


async def test_the_reads_of_a_case_do_not_grow_with_its_products() -> None:
    async with _database() as db, db.sessions() as session:
        org_id = await _world(session)
        few = await _case(
            session, org_id, {k: (WINDOWS | PRODUCTS)[k] for k in ("Windows 10 Version 22H2", "Google Chrome")}
        )
        many = await _case(session, org_id, WINDOWS | PRODUCTS)
        await software_store.stored_product_keys(session, org_id)
        with _inventory_reads(db.engine) as of_few:
            await _read(session, few)
        with _inventory_reads(db.engine) as of_many:
            await _read(session, many)
        assert of_few and len(of_many) == len(of_few)


@pytest.mark.parametrize("cap", [pytest.param(None, id="together"), pytest.param(3, id="past-the-cap")])
async def test_every_product_gets_the_rows_of_its_own_read(monkeypatch: pytest.MonkeyPatch, cap: int | None) -> None:
    async def alone(_db: Any, _org: Any, _labels: Any, **_kw: Any) -> plan_reads.PlanReads:
        return plan_reads.PlanReads()

    together = running_reads.asset_rows

    async def one_by_one(db: Any, org: Any, labels: Any, **kw: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for label in labels:
            out |= await together(db, org, [label], **kw)
        return out

    async with _database() as db, db.sessions() as session:
        org_id = await _world(session)
        case = await _case(session, org_id, WINDOWS | PRODUCTS)
        with monkeypatch.context() as single:
            single.setattr(running_reads, "running", alone)
            single.setattr(running_reads, "asset_rows", one_by_one)
            expected = await _read(session, case)
        if cap:
            monkeypatch.setattr(inventory_rows, "MAX_INVENTORY_JOIN_ROWS", cap)
        running, affected = await _read(session, case)
        assert (running, affected) == expected
        status = {row["name"]: row["status"] for row in affected["assets"]}
        assert status == {"laptop-1": "below_fixed", "laptop-2": "fixed", "server-1": "below_fixed"}
        assert running["same_product_elsewhere"]["asset_count"] == 1
        shown = next(row["versions"] for row in affected["assets"] if row["name"] == "laptop-1")
        assert {"Google Chrome 150.0", "Zipper 1.0"} <= set(shown)


async def test_a_failed_read_of_every_product_leaves_each_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as db, db.sessions() as session:
        org_id = await _world(session)
        case = await _case(session, org_id, WINDOWS | PRODUCTS)
        expected = await _read(session, case)
        real = inventory_rows.read_asset_rows

        async def refused(*args: Any, **kw: Any) -> Any:
            if kw.get("stored") is not None and args[3] is None:
                raise RuntimeError("statement timeout")
            return await real(*args, **kw)

        monkeypatch.setattr(inventory_rows, "read_asset_rows", refused)
        assert await _read(session, case) == expected
