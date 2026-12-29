# SPDX-License-Identifier: Apache-2.0

"""Overlapping reloads of the CTEM home and cases pages share their builds (#7315).

Each reload built the overview and the measures again, every case of the organization in memory each time, and nothing
bounded how many ran at once. Deterministic: the case reads are counted while a gate holds them, never timed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api import deps
from app.api.v1 import ctem_cases as api_module
from app.core.database import get_db
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core.shared_reads import SharedReads
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.signals import signals as signal_store

ROUTES = ["/ctem-cases/overview", "/ctem-cases/measures"]


class _Session:
    """A request's session: whether it still holds a pooled connection."""

    def __init__(self) -> None:
        self.open = True

    def in_transaction(self) -> bool:
        return self.open

    async def commit(self) -> None:
        self.open = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    seen = SimpleNamespace(
        gate=asyncio.Event(), started=0, running=0, most=0, arrived=0, sessions=[], fails=False, viewers=[]
    )
    organization = uuid.uuid4()

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=organization)

    async def list_cases(_db: Any, **_options: Any) -> list[Any]:
        seen.started += 1
        seen.running += 1
        seen.most = max(seen.most, seen.running)
        try:
            await seen.gate.wait()
        finally:
            seen.running -= 1
        if seen.fails:
            raise RuntimeError("the database went away")
        return []

    async def viewer_view(_db: Any, user_id: str, _vertical: str, **_options: Any) -> view_of.ViewerView:
        seen.viewers.append(user_id)
        return view_of.ViewerView()

    async def nothing(*_args: Any, **_options: Any) -> dict[Any, Any]:
        return {}

    async def reader(_db: Any, _user: Any) -> None:
        return None

    @asynccontextmanager
    async def own_session() -> AsyncIterator[Any]:
        yield SimpleNamespace()

    # A semaphore some request waited on belongs to that test's event loop.
    monkeypatch.setattr(api_module, "_whole_read_slots", asyncio.Semaphore(api_module.WHOLE_READS_AT_ONCE))
    monkeypatch.setattr(api_module, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api_module, "get_primary", primary)
    monkeypatch.setattr(api_module, "detail_session", own_session)
    monkeypatch.setattr(ctem_access, "signal_reader", reader)
    monkeypatch.setattr(signal_store, "observed_by_case", nothing)
    monkeypatch.setattr(store, "list_cases", list_cases)
    monkeypatch.setattr(store, "position_events_of", nothing)
    monkeypatch.setattr(store, "measure_events_of", nothing)
    monkeypatch.setattr(view_of, "viewer_view", viewer_view)

    async def current_user(request: Request) -> Any:
        return SimpleNamespace(id=uuid.UUID(request.headers["x-viewer"]), ctem_vertical=None, is_admin=False)

    async def session() -> _Session:
        seen.arrived += 1
        opened = _Session()
        seen.sessions.append(opened)
        return opened

    app = FastAPI()
    app.include_router(api_module.router, prefix="/ctem-cases")
    app.dependency_overrides[api_module._require_ctem_right] = lambda: None
    app.dependency_overrides[deps.get_current_user] = current_user
    app.dependency_overrides[get_db] = session
    seen.app = app
    return seen


async def _until(condition: Any) -> None:
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.005)


async def _overlapping(world: Any, path: str, viewers: list[uuid.UUID], *, builds: int) -> list[httpx.Response]:
    """One request per viewer, all waiting before any case read answers."""
    transport = httpx.ASGITransport(app=world.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        calls = [asyncio.create_task(client.get(path, headers={"x-viewer": str(v)})) for v in viewers]
        # A request that gave its connection back is waiting for a build, whatever the runner's speed.
        await _until(lambda: world.arrived == len(viewers) and not any(s.open for s in world.sessions))
        await _until(lambda: world.started >= builds)
        world.gate.set()
        return list(await asyncio.gather(*calls))


@pytest.mark.parametrize("path", ROUTES)
async def test_overlapping_reloads_of_one_viewer_build_once(world: Any, path: str) -> None:
    viewer = uuid.uuid4()
    answers = await _overlapping(world, path, [viewer] * 5, builds=1)
    assert [r.status_code for r in answers] == [200] * 5
    assert world.started == 1
    assert len({r.text for r in answers}) == 1
    assert sum("build-shared" in r.headers["server-timing"] for r in answers) == 4
    assert len(api_module._shared_bodies) == 0


@pytest.mark.parametrize("path", ROUTES)
async def test_a_load_after_the_build_ended_reads_again(world: Any, path: str) -> None:
    world.gate.set()
    headers = {"x-viewer": str(uuid.uuid4())}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app), base_url="http://test") as client:
        for _ in range(2):
            assert (await client.get(path, headers=headers)).status_code == 200
    assert world.started == 2


async def test_two_viewers_never_share_a_build(world: Any) -> None:
    viewers = [uuid.uuid4(), uuid.uuid4()]
    await _overlapping(world, ROUTES[0], viewers, builds=2)
    assert world.started == 2
    assert sorted(world.viewers) == sorted(map(str, viewers))


async def test_the_builds_of_many_viewers_are_bounded(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "_whole_read_slots", asyncio.Semaphore(2))
    answers = await _overlapping(world, ROUTES[0], [uuid.uuid4() for _ in range(6)], builds=2)
    assert [r.status_code for r in answers] == [200] * 6
    assert world.started == 6
    assert world.most == 2


async def test_a_failed_build_answers_every_request_and_is_not_kept(world: Any) -> None:
    world.fails = True
    answers = await _overlapping(world, ROUTES[0], [uuid.uuid4()] * 3, builds=1)
    assert [r.status_code for r in answers] == [500] * 3
    assert world.started == 1
    assert len(api_module._shared_bodies) == 0


async def test_a_client_that_goes_away_never_stops_the_build_of_the_others() -> None:
    reads: SharedReads[str, int] = SharedReads()
    gate = asyncio.Event()

    async def build() -> int:
        await gate.wait()
        return 7

    first = asyncio.create_task(reads.read("k", build))
    await _until(lambda: reads.joins("k"))
    second = asyncio.create_task(reads.read("k", build))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    assert await second == 7
    assert not reads.joins("k")
