"""#3164: a posture read past the stamp window serves the held stamp and recomputes it in the background.

The posture inputs stamp reads every asset record and software of the store (440 ms of a
2,032 ms cached posture read on ctem.one). Only the first read of a worker waits on it; past
the 60 s window the held stamp answers and one background refresh replaces it.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ctem_metrics
from app.services.ctem.reporting import posture_inputs as ctem_posture_inputs

#: The request's session, as the posture route passes it (a marker: the stamp read is faked).
REQUEST_DB = cast(AsyncSession, "request-db")


class _Session:
    async def __aenter__(self) -> str:
        return "own-session"

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_a_stale_stamp_is_served_and_refreshed_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    calls: list[Any] = []

    async def stamp(db: Any) -> str:
        calls.append(db)
        if db == "own-session":
            await gate.wait()
            return "org:new"
        return "org:first"

    monkeypatch.setattr(ctem_posture_inputs, "posture_inputs_stamp", stamp)
    monkeypatch.setattr(ctem_metrics, "async_session", lambda: _Session())

    assert await ctem_metrics._profile_stamp(REQUEST_DB) == "org:first"
    held_at, _ = ctem_metrics._profile_stamp_memo["stamp"]
    ctem_metrics._profile_stamp_memo["stamp"] = (held_at - ctem_metrics._PROFILE_STAMP_TTL - 1, "org:first")

    # Past the window: the held stamp answers at once, twice, with one refresh started.
    assert await ctem_metrics._profile_stamp(REQUEST_DB) == "org:first"
    assert await ctem_metrics._profile_stamp(REQUEST_DB) == "org:first"
    assert len(ctem_metrics._profile_stamp_tasks) == 1
    task = next(iter(ctem_metrics._profile_stamp_tasks))

    gate.set()
    await task
    assert calls == ["request-db", "own-session"]
    assert await ctem_metrics._profile_stamp(REQUEST_DB) == "org:new"
    assert not ctem_metrics._profile_stamp_tasks


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_held_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(db: Any) -> str:
        raise RuntimeError("database down")

    monkeypatch.setattr(ctem_posture_inputs, "posture_inputs_stamp", broken)
    monkeypatch.setattr(ctem_metrics, "async_session", lambda: _Session())
    ctem_metrics._profile_stamp_memo["stamp"] = (-1e9, "org:held")

    assert await ctem_metrics._profile_stamp(REQUEST_DB) == "org:held"
    await asyncio.gather(*ctem_metrics._profile_stamp_tasks)
    assert ctem_metrics._profile_stamp_memo["stamp"][1] == "org:held"
