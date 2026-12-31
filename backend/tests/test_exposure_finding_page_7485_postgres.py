# SPDX-License-Identifier: Apache-2.0

"""#7485 on a real PostgreSQL: the stored findings get their address once, and no sighting empties it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.services import exposure_findings as ef
from app.services.ctem.repairs import finding_address_backfill as backfill
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=3)
AEV = "https://aev.example.com/admin/assets/"


def _database() -> Any:
    return scratch_database("findingaddress7485", tables=ALL_TABLES, extensions=("vector",))


async def _organization(session: AsyncSession, role: str = "primary") -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name=role, role=role, relationship=None if role == "primary" else "customer")
    session.add(org)
    await session.flush()
    return org.id


def _finding(org: uuid.UUID, provider: str, external_id: str, **kw: Any) -> ExposureFinding:
    values: dict[str, Any] = {
        "organization_id": org,
        "source_provider": provider,
        "source_kind": "listener",
        "integration_id": "i-1",
        "asset_key": f"asset-{external_id}",
        "finding_key": f"check-{external_id}",
        "kind": "exposure",
        "trigger_path": "new_exposure",
        "state": "open",
        "identity_keys": [],
        "asset_quality": "stable",
        "external_id": external_id,
        "first_seen_at": OLD,
        "last_seen_at": OLD,
        "updated_at": OLD,
    }
    return ExposureFinding(**{**values, **kw})


def _signal(org: uuid.UUID, provider: str, external_id: str, evidence: dict[str, Any], **kw: Any) -> CtemSignal:
    values: dict[str, Any] = {
        "organization_id": org,
        "trigger_path": "new_exposure",
        "lens": "world",
        "source_provider": provider,
        "source_external_id": external_id,
        "subject_kind": "asset",
        "subject_ref": f"asset-{external_id}",
        "dedupe_key": uuid.uuid4().hex,
        "state": "watchlist",
        "evidence": evidence,
        "first_seen_at": OLD,
        "observed_at": OLD,
        "last_seen_at": OLD,
        "recorded_via": "listener",
        "recorded_by": "system",
    }
    return CtemSignal(**{**values, **kw})


async def _links(session: AsyncSession) -> dict[tuple[str, str | None], str | None]:
    f = ExposureFinding
    rows = await session.execute(select(f.source_provider, f.external_id, f.source_link))
    return {(p, e): link for p, e, link in rows.all()}


async def _rest(session: AsyncSession) -> set[tuple[Any, ...]]:
    f = ExposureFinding
    rows = await session.execute(
        select(f.id, f.state, f.first_seen_at, f.last_seen_at, f.updated_at, f.fixed_at, f.finding_key, f.asset_key)
    )
    return {tuple(r) for r in rows.all()}


async def test_a_stored_finding_gets_its_address_once_from_its_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backfill, "BATCH", 2)
    async with _database() as db:
        async with db.sessions() as session:
            org, other = await _organization(session), await _organization(session, "tracked")
            for n in range(5):
                session.add(_finding(org, "openaev", f"o-{n}", state="fixed" if n == 1 else "open"))
                session.add(_signal(org, "openaev", f"o-{n}", {"platform_url": f"{AEV}o-{n}"}))
            # The last seen signal wins, the home page of the platform is no page, a refused address neither.
            session.add(_signal(org, "openaev", "o-0", {"platform_url": f"{AEV}newer"}, last_seen_at=NOW))
            session.add(_finding(org, "openaev", "home"))
            session.add(_signal(org, "openaev", "home", {"platform_url": "https://aev.example.com"}))
            session.add(_finding(org, "github", "unsafe"))
            session.add(_signal(org, "github", "unsafe", {"alert_url": "https://u:p@example.com/a"}))
            session.add(_finding(org, "github", "kept", source_link="https://github.com/acme/api/1"))
            session.add(_signal(org, "github", "kept", {"alert_url": "https://github.com/acme/api/2"}))
            # Neither another source nor another organization gives an address, and Defender sends none.
            session.add(_finding(org, "github", "mine"))
            session.add(_signal(org, "gitlab", "mine", {"finding_url": "https://git.example.com/a"}))
            session.add(_signal(other, "github", "mine", {"alert_url": "https://github.com/other/1"}))
            session.add(_finding(org, "defender", "m-1:CVE-2026-0001:a/b"))
            await session.commit()
            before = await _rest(session)

        assert await backfill.run_repair() == {"github": 0, "gitlab": 0, "horizon3": 0, "openaev": 5, "wiz": 0}
        assert await backfill.run_repair() == {"github": 0, "gitlab": 0, "horizon3": 0, "openaev": 0, "wiz": 0}

        async with db.sessions() as session:
            assert await _rest(session) == before
            assert await _links(session) == {
                ("openaev", "o-0"): f"{AEV}newer",
                **{("openaev", f"o-{n}"): f"{AEV}o-{n}" for n in range(1, 5)},
                ("openaev", "home"): None,
                ("github", "unsafe"): None,
                ("github", "kept"): "https://github.com/acme/api/1",
                ("github", "mine"): None,
                ("defender", "m-1:CVE-2026-0001:a/b"): None,
            }


async def _record(session: AsyncSession, org: uuid.UUID, external_id: str, link: str, *, close_gone: bool) -> None:
    row = ef.FindingRow(
        asset_key="asset-1", finding_key="check-1", kind="exposure", external_id=external_id, source_link=link
    )
    result = await ef.record(
        session,
        organization_id=org,
        provider="openaev",
        integration_id="i-1",
        source_kind="listener",
        rows={"asset-1": [row]},
        complete=True,
        close_gone=close_gone,
    )
    assert (result.written, result.errors) == (1, 0)
    await session.commit()


@pytest.mark.parametrize("close_gone", [False, True])
async def test_a_sighting_without_an_address_keeps_the_stored_one(close_gone: bool) -> None:
    async with _database() as db, db.sessions() as session:
        org = await _organization(session)
        await _record(session, org, "o-1", f"{AEV}o-1", close_gone=close_gone)
        await _record(session, org, "o-1", "", close_gone=close_gone)
        assert await _links(session) == {("openaev", "o-1"): f"{AEV}o-1"}
        await _record(session, org, "o-1", f"{AEV}moved", close_gone=close_gone)
        assert await _links(session) == {("openaev", "o-1"): f"{AEV}moved"}


async def test_a_whole_read_of_another_record_never_keeps_the_address_of_the_former() -> None:
    async with _database() as db, db.sessions() as session:
        org = await _organization(session)
        await _record(session, org, "o-1", f"{AEV}o-1", close_gone=True)
        await _record(session, org, "o-2", "", close_gone=True)
        assert await _links(session) == {("openaev", "o-2"): None}
