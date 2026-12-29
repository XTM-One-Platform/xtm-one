# SPDX-License-Identifier: Apache-2.0

"""#6303 on PostgreSQL: the case page folds its names from the identifier index the worker holds.

A case view with no cached view scanned every source record of the organization to resolve the few
names of one case. The page is read here through its route function, on an inventory and a case of
signals: once the index is held, no statement of an open reads the source records whole, the page
and its chat share one scoped view, and the names resolve to the assets the lookup as asked answers.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.user import User
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.assets import identifier_index
from app.services.ctem.assets import version_match as ctem_version_match
from app.services.ctem.cases import case_asset_table as ctem_case_asset_table
from app.services.ctem.cases import cases_source as ctem_cases_source
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as ctem_cases_view
from app.services.ctem.reporting import cases_view as ctem_ctem_cases_view
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ASSETS = 60


@asynccontextmanager
async def _database() -> AsyncIterator[ScratchDatabase]:
    async with scratch_database("ctemcasepage6303", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


@pytest.fixture(autouse=True)
def _alone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A Redis of the test's own, no background build, and no index held from another test."""
    redis = FakeRedis()

    async def own_redis() -> Any:
        return redis

    monkeypatch.setattr(view_generation, "redis", own_redis)
    monkeypatch.setattr(ctem_cases_view, "_revalidate", lambda *_a, **_k: None)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    identifier_index._identifier_memo.clear()
    yield
    identifier_index._identifier_memo.clear()


def _name(n: int) -> str:
    return f"host-{n:05d}.corp.example"


async def _world(session: AsyncSession, *, assets: int = ASSETS) -> dict[str, Any]:
    """An organization of *assets* hosts, an administrator, and a case of three signals on three hosts."""
    org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
    admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Admin",
        hashed_password="x",
        role="admin",
    )
    session.add_all([org, admin])
    await session.flush()
    rows = [
        OrganizationAsset(
            id=uuid.uuid4(), organization_id=org.id, canonical_key=_name(n), name=_name(n), name_key=_name(n), fields={}
        )
        for n in range(assets)
    ]
    session.add_all(rows)
    await session.flush()
    session.add_all(
        OrganizationAssetSource(
            organization_id=org.id,
            asset_id=row.id,
            source="intune",
            external_id=f"intune-{n}",
            identifiers={
                "hostname": [_name(n).split(".")[0]],
                "fqdn": [_name(n)],
                "ip": [f"10.0.{n // 250}.{n % 250}"],
            },
        )
        for n, row in enumerate(rows)
    )
    case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Three hosts",
        remediation_kind="investigate",
        keys=[f"case-{uuid.uuid4().hex[:8]}"],
        pinned_issues=[],
        state="analyzing",
        state_since=NOW,
        owner_user_id=admin.id,
        fixed_versions={},
        validations=[],
    )
    session.add(case)
    await session.flush()
    for n in range(3):
        signal = CtemSignal(
            id=uuid.uuid4(),
            organization_id=org.id,
            case_id=case.id,
            trigger_path="new_vulnerability",
            lens="inside",
            source_provider="defender",
            subject_kind="asset",
            subject_ref=_name(n).split(".")[0],
            dedupe_key=f"signal-{n}",
            evidence={},
            state="case_opened",
            decision={"outcome": "case"},
            recorded_via="listener",
            recorded_by="system",
            first_seen_at=NOW,
            last_seen_at=NOW,
            observed_at=NOW,
            seen_count=1,
        )
        session.add(signal)
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.commit()
    return {"org": org.id, "admin": admin.id, "case": case.id, "assets": rows}


async def _open(db: ScratchDatabase, world: dict[str, Any]) -> dict[str, Any]:
    async with db.sessions() as session:
        user = await session.get(User, world["admin"])
        body: dict[str, Any] = await api.get_ctem_case(world["case"], Response(), session, user)
        return body


@contextmanager
def _statements(engine: AsyncEngine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen.append(re.sub(r"\s+", " ", statement))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


def _whole_source_scans(statements: list[str]) -> list[str]:
    """The reads of every source record of the organization: its identifiers, filtered on the organization alone."""
    return [
        s
        for s in statements
        if "organization_asset_sources.identifiers" in s
        and re.search(r"WHERE organization_asset_sources\.organization_id = \S+$", s.strip())
    ]


async def test_an_open_with_the_index_held_never_scans_the_source_records() -> None:
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        assert await ctem_cases_source.warm_identifier_index() is True
        with _statements(db.engine) as seen:
            body = await _open(db, world)
        assert seen and _whole_source_scans(seen) == []
        # The signals name the hosts by their short name; the page shows the inventory's own.
        assert {a for i in body["issues"] for a in i.get("assets") or []} == {_name(n) for n in range(3)}


async def test_a_cold_worker_reads_the_index_once_for_concurrent_opens() -> None:
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        with _statements(db.engine) as seen:
            await asyncio.gather(_open(db, world), _open(db, world), _open(db, world))
            await _open(db, world)
        assert len(_whole_source_scans(seen)) == 1


async def test_the_page_and_its_chat_share_one_scoped_view(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []
    real = ctem_ctem_cases_view.read_case_view

    async def counted(db: Any, user_id: str, vertical: str, members: list[str]) -> Any:
        reads.append(user_id)
        return await real(db, user_id, vertical, members)

    monkeypatch.setattr(ctem_ctem_cases_view, "read_case_view", counted)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        first, second = await asyncio.gather(_open(db, world), _open(db, world))
        assert len(reads) == 1
        assert first["issues"] == second["issues"]


async def test_the_running_versions_are_read_while_the_affected_assets_are(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each phase waits for the other to have started: read one after the other, the open never answers."""
    started = {"versions": asyncio.Event(), "affected": asyncio.Event()}
    affected_for_case = ctem_case_asset_table.affected_for_case

    async def versions_read(_case: Any) -> None:
        started["versions"].set()
        await asyncio.wait_for(started["affected"].wait(), 10)

    async def affected_read(*args: Any, **kw: Any) -> Any:
        started["affected"].set()
        await asyncio.wait_for(started["versions"].wait(), 10)
        return await affected_for_case(*args, **kw)

    monkeypatch.setattr(ctem_version_match, "shared_for_case", versions_read)
    monkeypatch.setattr(ctem_case_asset_table, "affected_for_case", affected_read)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        body = await _open(db, world)
        assert len(body["affected_assets"]["assets"]) == 3


async def test_the_held_index_answers_what_the_lookup_as_asked_answers() -> None:
    async with _database() as db, db.sessions() as session:
        world = await _world(session)
        shared = OrganizationAssetSource(
            organization_id=world["org"],
            asset_id=world["assets"][8].id,
            source="runzero",
            external_id="rz-8",
            identifiers={"ip": ["10.0.0.9"]},
        )
        session.add(shared)
        await session.commit()
        names = [
            _name(4),
            "host-00005",
            "10.0.0.6",
            "intune:intune-7",
            "10.0.0.9",  # held by two assets: ambiguous, left out by both
            "host-00005.other.example",
            "unknown-host",
        ]
        asked: dict[str, list[tuple[str, str]]] = {}
        held: dict[str, list[tuple[str, str]]] = {}
        index = await asset_store.identifier_index(session, world["org"])
        by_lookup = await ctem_case_assets.inventory_names(session, world["org"], names, ambiguous=asked)
        by_index = await ctem_case_assets.inventory_names(session, world["org"], names, index=index, ambiguous=held)
        assert by_index == by_lookup
        assert set(by_lookup) == {_name(4), "host-00005", "10.0.0.6", "intune:intune-7"}
        assert {k: sorted(v) for k, v in held.items()} == {k: sorted(v) for k, v in asked.items()}
        assert set(held) == {"10.0.0.9"}


async def test_a_stale_index_answers_and_is_read_again_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        assert await ctem_cases_source.warm_identifier_index() is True
        key = str(world["org"])
        read_at, first = identifier_index._identifier_memo[key]
        identifier_index._identifier_memo[key] = (read_at - identifier_index.REACH_MEMO_SECONDS - 1, first)
        async with db.sessions() as session:
            asset = (
                await session.execute(select(OrganizationAsset).where(OrganizationAsset.id == world["assets"][0].id))
            ).scalar_one()
            asset.name = "renamed.corp.example"
            await session.commit()
        assert await identifier_index.held_identifier_index(world["org"]) is first
        await identifier_index._IDENTIFIER_READS[key]
        second = await identifier_index.held_identifier_index(world["org"])
        assert second is not first
        assert second.assets[world["assets"][0].id].name == "renamed.corp.example"


async def test_an_index_that_cannot_be_read_leaves_the_page_answering(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("inventory unreadable")

    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session)
        monkeypatch.setattr(asset_store, "identifier_index", broken)
        body = await _open(db, world)
        # Looked up as asked: the names still fold.
        assert {a for i in body["issues"] for a in i.get("assets") or []} == {_name(n) for n in range(3)}
        assert identifier_index._identifier_memo == {}
