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
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.util import await_only

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationAssetSource,
)
from app.models.user import User
from app.services.ctem.assets import identifier_index, version_match
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database
from tests.test_ctem_cases_view_cache import FakeRedis

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ROUND_TRIP_SECONDS = 0.02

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


@pytest.mark.parametrize("shape", sorted(SHAPES))
async def test_measure(shape: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> None:
    caplog.set_level("INFO", logger=api.logger.name)
    async with _database() as db:
        async with db.sessions() as session:
            world = await _world(session, *SHAPES[shape])
        with _round_trips(db.engine) as seen:
            for label in ("first", "repeat", "other pod"):
                if label == "other pod":
                    _cold_worker()
                seen.clear()
                caplog.clear()
                _body, took = await _open(db, world)
                line = next(r.getMessage() for r in caplog.records if "case page of" in r.getMessage())
                with capsys.disabled():
                    print(f"\n### {shape} {label}: {took * 1000:.0f} ms, {len(seen)} statements\n{line}")
                    print(_body["device_list"])
                await asyncio.sleep(3)
