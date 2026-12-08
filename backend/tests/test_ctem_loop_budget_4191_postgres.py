"""The web loop stays under its budget while an organization of production size is synced (#4191, slice 4).

On ctem.one a full endpoint sync held the web worker's event loop 2.5 to 7 s at a time: the asset store
rebuild built one ORM object per row, the background passes validated the whole profile on every read.
Slices 1 to 3 moved that work into Core bulk statements, threads and a shared profile build. This test
replays the sync's write path on PostgreSQL with a few thousand devices and their software, next to a
heartbeat task that measures how late the loop wakes it, and holds the longest stall under
``BUDGET_SECONDS`` (500 ms, the issue's target for a web worker).

It is a measure, not a unit test (skill section 17: no wall clock in the default suites): it runs only
with ``CTEM_LOOP_BUDGET=1``, on a runner it has to itself. ``CTEM_LOOP_BUDGET_ASSETS`` sets the size
(3,000 devices by default). The figures of every step are logged, the measure of the next change.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_context import OrganizationContextVersion
from app.services import organization_asset_store as store
from app.services import organization_context as context
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

BUDGET_SECONDS = 0.5
BEAT_SECONDS = 0.01
SOFTWARE_PER_DEVICE = 8

logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _asked() -> None:
    if os.environ.get("CTEM_LOOP_BUDGET") != "1":
        pytest.skip("a timing measure on thousands of rows: CTEM_LOOP_BUDGET=1 runs it")


def _devices(count: int) -> list[dict[str, Any]]:
    return [
        {
            "name": f"host-{i:05d}",
            "category": "host",
            "source": "defender",
            "external_id": f"ep-{i:05d}",
            "hostname": f"host-{i:05d}.lab",
            "ip": [f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}"],
        }
        for i in range(count)
    ]


def _software(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """What an endpoint source reads per device: ``SOFTWARE_PER_DEVICE`` products each."""
    return {
        row["external_id"]: [
            {"vendor": f"Vendor{s}", "product": f"Product{s}", "version": f"{s}.{i % 5}"}
            for s in range(SOFTWARE_PER_DEVICE)
        ]
        for i, row in enumerate(rows)
    }


class _Heartbeat:
    """A task waking every ``BEAT_SECONDS``: the longest delay past that is the longest loop stall."""

    def __init__(self) -> None:
        self.longest = 0.0
        self._task: asyncio.Task[None] | None = None

    async def _beat(self) -> None:
        while True:
            before = time.monotonic()
            await asyncio.sleep(BEAT_SECONDS)
            self.longest = max(self.longest, time.monotonic() - before - BEAT_SECONDS)

    def __enter__(self) -> _Heartbeat:
        self._task = asyncio.get_running_loop().create_task(self._beat())
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._task is not None:
            self._task.cancel()


async def _measured[T](steps: dict[str, tuple[float, float]], name: str, work: Awaitable[T]) -> T:
    with _Heartbeat() as beat:
        started = time.monotonic()
        await asyncio.sleep(0)  # the heartbeat is scheduled before the work holds the loop
        answer = await work
        await asyncio.sleep(BEAT_SECONDS * 2)  # the last beat lands
    steps[name] = (time.monotonic() - started, beat.longest)
    return answer


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemloopbudget", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def test_a_full_sync_of_a_large_organization_never_holds_the_loop_past_the_budget(caplog: Any) -> None:
    from app.core.loop_watchdog import EventLoopWatchdog

    # The watchdog's in-stall stack names what held the loop, so a failure says where to look.
    watchdog = EventLoopWatchdog(threshold_seconds=BUDGET_SECONDS * 0.6, interval_seconds=0.05, name="budget-4191")
    caplog.set_level("WARNING", logger="app.loop_watchdog")
    steps: dict[str, tuple[float, float]] = {}
    watchdog.start()
    try:
        await _sync(steps)
    finally:
        watchdog.stop()
    stacks = [r.getMessage() for r in caplog.records if "BLOCKED" in r.getMessage()]
    over = {name: round(stall, 3) for name, (_seconds, stall) in steps.items() if stall > BUDGET_SECONDS}
    assert over == {}, f"loop held past {BUDGET_SECONDS} s: {over}\n" + "\n\n".join(stacks[:3])


async def _sync(steps: dict[str, tuple[float, float]]) -> None:
    count = int(os.environ.get("CTEM_LOOP_BUDGET_ASSETS", "3000"))
    rows = _devices(count)
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        session.add(
            OrganizationContextVersion(
                organization_id=org.id, version=1, profile={"assets_exposure": rows}, source="api"
            )
        )
        await session.flush()
        await _measured(steps, "first build", store.ensure_built(session))
        await session.commit()
        software = _software(rows)
        changed = await _measured(
            steps,
            "endpoint software",
            store.replace_endpoint_software(session, org.id, "defender", software, complete=True),
        )
        await _measured(steps, "rebuild", store.rebuild_from_profile(session, org.id))
        await session.commit()
        version = await context.current_version(session, org.id)
        first = await _measured(steps, "hydrated profile", context.hydrated_profile(session, version))
        again = await _measured(steps, "hydrated profile again", context.hydrated_profile(session, version))
    for name, (seconds, stall) in steps.items():
        logger.warning(
            "loop budget #4191: %d devices, %s: %.2f s, longest stall %.0f ms", count, name, seconds, stall * 1000
        )
    assert changed == count
    assert len(first.assets_exposure) == len(again.assets_exposure) == min(count, context.PROFILE_ASSET_CAP)
