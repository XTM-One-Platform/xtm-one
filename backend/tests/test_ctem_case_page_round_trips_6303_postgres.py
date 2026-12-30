# SPDX-License-Identifier: Apache-2.0

"""#6303 on PostgreSQL: how long an open of the case page takes when every statement costs a round trip.

On ctem.one a statement costs the pod 7 to 70 ms, whatever it reads. :func:`_round_trips` adds that cost to every
statement, on the event loop, so concurrent sessions still overlap as they do in production.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.util import await_only

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationAssetSource,
)
from app.models.user import User
from app.services.ctem.assets import identifier_index, version_match
from app.services.ctem.cases import kept_devices, view_generation
from app.services.ctem.reporting import cases_view
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ROUND_TRIP_SECONDS = 0.02
#: The most statements a repeat open sends: 36 to 37 today, 64 to 95 before #6303 kept the device list.
MAX_REPEAT_STATEMENTS = 45

#: The four slow cases of ctem.one, by shape: remediation kind, devices, signals per device.
SHAPES = {
    "one-device": ("patch", 1),
    "patch-86": ("patch", 86),
    "upgrade-40": ("upgrade", 40),
    "coverage-532": ("restore_coverage", 532),
}


@asynccontextmanager
async def _database() -> AsyncIterator[ScratchDatabase]:
    async with scratch_database("ctemcaseround6303", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


def _cold_worker() -> None:
    identifier_index._identifier_memo.clear()
    version_match._read_memo.clear()


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRedis]:
    client = FakeRedis()

    async def own_redis() -> Any:
        return client

    monkeypatch.setattr(view_generation, "redis", own_redis)
    monkeypatch.setattr(kept_devices, "_reading", {})
    monkeypatch.setattr(kept_devices, "_slots", None)
    monkeypatch.setattr(cases_view, "_revalidate", lambda *_a, **_k: None)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    _cold_worker()
    yield client
    _cold_worker()


def _name(n: int) -> str:
    return f"host-{n:05d}.corp.example"


async def _world(session: AsyncSession, kind: str, devices: int) -> dict[str, Any]:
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
            id=uuid.uuid4(),
            organization_id=org.id,
            canonical_key=_name(n),
            name=_name(n),
            name_key=_name(n),
            fields={
                "os_family": {"value": "Windows", "source": "edr"},
                "os_version": {"value": "10.0.26100.6000", "source": "edr"},
            },
        )
        for n in range(max(devices, 60))
    ]
    session.add_all(rows)
    await session.flush()
    for n, row in enumerate(rows):
        session.add(
            OrganizationAssetSource(
                organization_id=org.id,
                asset_id=row.id,
                source="edr",
                external_id=f"edr-{n}",
                identifiers={"hostname": [_name(n).split(".")[0]], "fqdn": [_name(n)]},
                last_seen_at=NOW,
            )
        )
        session.add(
            OrganizationAssetSoftware(
                organization_id=org.id,
                asset_id=row.id,
                vendor="Contoso",
                vendor_key="contoso",
                product="Agent",
                product_key="agent",
                version="1.0",
                sources=["edr"],
                last_seen_at=NOW,
            )
        )
    case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Slow case",
        remediation_kind=kind,
        product_label="Agent" if kind != "restore_coverage" else None,
        fixed_version="2.0" if kind == "upgrade" else None,
        keys=[f"case-{uuid.uuid4().hex[:8]}"],
        pinned_issues=[],
        state="analyzing",
        state_since=NOW,
        owner_user_id=admin.id,
        fixed_versions={"Agent": "2.0"} if kind == "patch" else {},
        validations=[],
    )
    session.add(case)
    await session.flush()
    for n in range(devices):
        signal = CtemSignal(
            id=uuid.uuid4(),
            organization_id=org.id,
            case_id=case.id,
            trigger_path="blind_spot" if kind == "restore_coverage" else "new_vulnerability",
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
    return {"org": org.id, "admin": admin.id, "case": case.id}


@contextmanager
def _round_trips(engine: AsyncEngine, seconds: float = ROUND_TRIP_SECONDS) -> Iterator[list[str]]:
    seen: list[str] = []

    def wait(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)
        await_only(asyncio.sleep(seconds))

    event.listen(engine.sync_engine, "before_cursor_execute", wait)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", wait)


async def _open(db: ScratchDatabase, world: dict[str, Any], kept: bool = True) -> tuple[dict[str, Any], float]:
    started = time.perf_counter()
    async with db.sessions() as session:
        user = await session.get(User, world["admin"])
        body = await api.get_ctem_case(world["case"], Response(), session, user, kept_devices=kept)
    return body, time.perf_counter() - started


async def _settle() -> None:
    while kept_devices._reading:
        await asyncio.gather(*kept_devices._reading.values())
        await asyncio.sleep(0)


def _database_of_line(caplog: pytest.LogCaptureFixture) -> str:
    line = next(r.getMessage() for r in reversed(caplog.records) if "case page of" in r.getMessage())
    return line.partition("; database: ")[2]


@pytest.mark.parametrize("shape", sorted(SHAPES))
async def test_a_repeat_open_reads_no_device_and_answers_under_two_seconds(
    shape: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=api.logger.name)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session, *SHAPES[shape])
        first, _ = await _open(db, world, kept=False)
        await _open(db, world)
        await _settle()
        with _round_trips(db.engine) as seen:
            for _pod in ("the same pod", "another pod"):
                caplog.clear()
                seen.clear()
                body, took = await _open(db, world)
                assert body["device_list"]["state"] == "current"
                assert body["device_list"]["as_of"]
                assert len(body["asset_table"]["rows"]) == len(first["asset_table"]["rows"]) > 0
                assert "case=" in _database_of_line(caplog)
                assert "details-inventory" not in _database_of_line(caplog), "the device part sends no statement"
                assert len(seen) <= MAX_REPEAT_STATEMENTS, seen
                assert took < 2
                _cold_worker()


#: Fields that carry the instant of their read.
_READ_AT = {"asset_count_as_of", "as_of", "device_list"}


def _without_instants(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_instants(v) for k, v in value.items() if k not in _READ_AT}
    if isinstance(value, list):
        return [_without_instants(v) for v in value]
    return value


@pytest.mark.parametrize("shape", ["one-device", "upgrade-40", "patch-86"])
async def test_the_kept_answer_is_the_live_one(shape: str) -> None:
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session, *SHAPES[shape])
        live, _ = await _open(db, world, kept=False)
        await _open(db, world)
        await _settle()
        kept, _ = await _open(db, world)
    assert "device_list" not in live
    assert _without_instants(jsonable_encoder(kept)) == _without_instants(jsonable_encoder(live))


async def test_a_slow_first_read_answers_the_page_with_the_list_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    go = asyncio.Event()
    devices_live = api._devices_live

    async def slow(*args: Any) -> dict[str, Any]:
        await go.wait()
        return await devices_live(*args)

    monkeypatch.setattr(api, "_devices_live", slow)
    monkeypatch.setattr(kept_devices, "FIRST_READ_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(kept_devices, "MIN_WAIT_SECONDS", 0.01)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session, *SHAPES["upgrade-40"])
        body, _ = await _open(db, world)
        assert body["device_list"]["state"] == "pending"
        assert "asset_table" not in body
        assert body["title"] == "Slow case"
        go.set()
        await _settle()
        body, _ = await _open(db, world)
        assert body["device_list"]["state"] == "current"
        assert len(body["asset_table"]["rows"]) == 40


async def test_a_person_sees_their_own_write_and_an_agents_write_keeps_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What an open answers once its read has ended: a loaded machine must not turn it into a pending one.
    monkeypatch.setattr(kept_devices, "FIRST_READ_BUDGET_SECONDS", 60.0)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session, *SHAPES["one-device"])
        first, _ = await _open(db, world)
        await _settle()

        async def write(actor: str) -> dict[str, Any]:
            async with db.sessions() as session:
                session.add(CtemCaseEvent(case_id=world["case"], actor=actor, kind="note", at=datetime.now(UTC)))
                await session.commit()
            body, _ = await _open(db, world)
            return dict(body["device_list"])

        assert (await write(str(uuid.uuid4())))["as_of"] == first["device_list"]["as_of"]
        after = await write(str(world["admin"]))
        assert after["state"] == "current"
        assert after["as_of"] > first["device_list"]["as_of"]
