# SPDX-License-Identifier: Apache-2.0

"""#6596 reopened, on PostgreSQL: the owners step of the case sweep keeps what it did when it is cut.

Every open case was stale at once under routing version 9: the step had no deadline and committed at its end
only, so each sweep was cancelled inside it and the next one started again from the first case.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
)
from app.models.user import User
from app.services.ctem.assets import identifier_index
from app.services.ctem.cases import case_owner as owner_of
from app.services.inventory.asset_owners import OwnerReads
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("CTEM_CASE_DEFAULT_OWNER", raising=False)
    identifier_index._identifier_memo.clear()
    yield
    identifier_index._identifier_memo.clear()


@asynccontextmanager
async def _stale_cases(name: str, count: int) -> AsyncIterator[tuple[Any, uuid.UUID, uuid.UUID, list[uuid.UUID]]]:
    """*count* open cases routed by version 8, the oldest first: ``(database, organization, admin, case ids)``."""
    async with scratch_database(name, tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(id=uuid.uuid4(), email="admin@test.local", full_name="A", hashed_password="x", role="admin")
            session.add_all([org, admin])
            await session.flush()
            cases = [
                CtemCase(
                    organization_id=org.id,
                    title=f"case {n}",
                    remediation_kind="other",
                    owner_routed="v8",
                    created_at=NOW + timedelta(seconds=n),
                )
                for n in range(count)
            ]
            session.add_all(cases)
            await session.commit()
            ids = [case.id for case in cases]
        yield db, org.id, admin.id, ids


async def _routed(db: Any) -> list[uuid.UUID]:
    """The cases whose mark is of the running routing version, as another session reads them, oldest first."""
    async with db.sessions() as session:
        rows = await session.execute(select(CtemCase.id, CtemCase.owner_routed).order_by(CtemCase.created_at))
        return [i for i, mark in rows.all() if str(mark).startswith(owner_of.ROUTED)]


def _spy(monkeypatch: pytest.MonkeyPatch, before: Any = None) -> list[uuid.UUID]:
    """The cases a pass reads the names of, in order; *before* runs at each, with their number so far."""
    seen: list[uuid.UUID] = []
    names = owner_of._routing_names

    async def spied(session: Any, case: Any, signals: Any) -> list[str]:
        seen.append(case.id)
        if before is not None:
            await before(len(seen))
        return await names(session, case, signals)

    monkeypatch.setattr(owner_of, "_routing_names", spied)
    return seen


async def test_a_pass_cancelled_midway_keeps_its_cases_and_the_next_one_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _stale_cases("ctemownercut", 5) as (db, _org, _admin, ids):
        reached = asyncio.Event()

        async def hang_at_the_third(number: int) -> None:
            if number == 3:
                reached.set()
                await asyncio.Event().wait()

        async def cut_pass() -> None:
            async with db.sessions() as session:
                await owner_of.backfill_owners(session, now=NOW, deadline=time.monotonic() + 60)

        with monkeypatch.context() as patch:
            _spy(patch, hang_at_the_third)
            running = asyncio.create_task(cut_pass())
            await asyncio.wait_for(reached.wait(), 30)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        assert await _routed(db) == ids[:2]

        seen = _spy(monkeypatch)
        async with db.sessions() as session:
            await owner_of.backfill_owners(session, now=NOW, deadline=time.monotonic() + 60)
            await session.commit()
        assert seen == ids[2:] and await _routed(db) == ids


async def test_a_pass_past_its_deadline_routes_one_case_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _stale_cases("ctemownerdeadline", 3) as (db, _org, _admin, ids):
        seen = _spy(monkeypatch)
        for done in (1, 2, 3):
            async with db.sessions() as session:
                await owner_of.backfill_owners(session, now=NOW, deadline=time.monotonic() - 1)
                await session.commit()
            assert await _routed(db) == ids[:done]
        assert seen == ids


async def test_a_case_taken_closed_or_held_since_the_batch_was_read_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _stale_cases("ctemownerraced", 5) as (db, _org, admin, ids), db.sessions() as holder:

        async def others_write(number: int) -> None:
            if number > 1:
                return
            async with db.sessions() as other:
                other.add(CtemCaseEvent(case_id=ids[1], actor=str(admin), kind="owner", at=NOW, to_value=str(admin)))
                taken, closed = await other.get(CtemCase, ids[1]), await other.get(CtemCase, ids[2])
                taken.owner_user_id, closed.state = admin, "resolved"
                await other.commit()
            await holder.execute(select(CtemCase).where(CtemCase.id == ids[3]).with_for_update())

        seen = _spy(monkeypatch, others_write)
        async with db.sessions() as session:
            # A row another writer holds is skipped, never waited on.
            await asyncio.wait_for(
                owner_of.backfill_owners(session, now=NOW, deadline=time.monotonic() + 60), timeout=30
            )
            await session.commit()
        assert seen == [ids[0], ids[4]] and await _routed(db) == [ids[0], ids[4]]
        await holder.rollback()
        async with db.sessions() as session:
            assert (await session.get(CtemCase, ids[1])).owner_user_id == admin
            await owner_of.backfill_owners(session, now=NOW, deadline=time.monotonic() + 60)
            await session.commit()
        assert seen[2:] == [ids[3]]


async def test_shared_reads_route_alike_and_scan_the_groups_once() -> None:
    async with _stale_cases("ctemownerreads", 0) as (db, org, admin, _ids):
        async with db.sessions() as session:
            group = OrganizationAssetGroup(
                id=uuid.uuid4(), organization_id=org, source="s", external_id="g", name="Hosts", name_key="hosts"
            )
            session.add(group)
            session.add(
                OrganizationAssetOwner(
                    organization_id=org,
                    subject_kind="asset_group",
                    subject_key=str(group.id),
                    owner_user_id=admin,
                    origin="person",
                )
            )
            # The web application is foreign to the hosts of its group: it never takes their owner (#5114).
            for name, category in (("h-1", "endpoint"), ("h-2", "endpoint"), ("h-3", "endpoint"), ("w-1", "web_app")):
                asset = OrganizationAsset(
                    id=uuid.uuid4(), organization_id=org, canonical_key=name, name=name, name_key=name, fields={}
                )
                session.add(asset)
                await session.flush()
                record = OrganizationAssetRecord(
                    id=uuid.uuid4(),
                    organization_id=org,
                    source="s",
                    external_id=name,
                    asset_id=asset.id,
                    name=name,
                    name_key=name,
                    category=category,
                )
                session.add(record)
                await session.flush()
                session.add(OrganizationAssetGroupMember(group_id=group.id, record_id=record.id, source="s"))
            await session.commit()

        scans: list[str] = []

        def statement(_conn: Any, _cursor: Any, sql: str, *_rest: Any) -> None:
            if "organization_asset_group_members" in sql and ("count(" in sql or "DISTINCT" in sql):
                scans.append(sql)

        reads, nobody = OwnerReads(), (None, None)
        affected = [["h-1"], ["h-2", "h-3"], ["w-1"], ["h-1", "w-1"], ["h-1", "h-2", "h-3"]]
        async with db.sessions() as session:
            alone = [await owner_of.route_case(session, org, names, decider=nobody) for names in affected]
            event.listen(db.engine.sync_engine, "before_cursor_execute", statement)
            try:
                shared = [
                    await owner_of.route_case(session, org, names, decider=nobody, reads=reads) for names in affected
                ]
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", statement)
        assert shared == alone
        # The last case holds every host of the group: the kinds it is read against are the records left, as before.
        assert [route.owner for route in shared] == [admin, admin, None, admin, None]
        assert shared[3].reason == "asset group: Hosts (1 of 2 devices of the case)"
        # Two scans of every group for the whole pass, whatever the number of cases.
        assert len(scans) == 2
