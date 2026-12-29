# SPDX-License-Identifier: Apache-2.0

"""#4671: the catch-up backlog order of the case reads is read once per worker, never on a list page's path.

On ctem.one the five pages of one Cases list load each read the backlog once its 20 s
window had passed (the ``catch-up`` phase, 0.4 to 1.9 s a page). Now:

- concurrent reads past the window share ONE read of the order;
- a held order past the window but younger than ``BACKLOG_STALE_SECONDS`` is answered
  at once while ONE background read refreshes it;
- a failed read is not memoized and every waiter sees the failure (``catch_up_places``
  answers ``{}``, as before).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_routing as routing


def _slow_backlog(monkeypatch: pytest.MonkeyPatch, cases: list[str], gate: asyncio.Event) -> list[int]:
    calls: list[int] = []

    async def plan(_db: Any, **_kw: Any) -> list[tuple[Any, str, int]]:
        calls.append(1)
        await gate.wait()
        return [(SimpleNamespace(id=cid), "loop", 0) for cid in cases]

    monkeypatch.setattr(routing, "plan_catch_up_asks", plan)
    return calls


async def test_concurrent_list_pages_share_one_backlog_read(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    calls = _slow_backlog(monkeypatch, ["a", "b", "c"], gate)
    pages = [asyncio.create_task(routing.catch_up_places(object(), [cid])) for cid in ("a", "b", "c", "a", "b")]  # type: ignore[arg-type]
    await asyncio.sleep(0)
    gate.set()
    places = await asyncio.gather(*pages)
    assert calls == [1]
    assert [next(iter(p.values()))["position"] for p in places] == [1, 2, 3, 1, 2]
    assert routing._backlog_inflight == {}


async def test_a_stale_order_is_served_at_once_and_refreshed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    calls = _slow_backlog(monkeypatch, ["b", "a"], gate)
    routing._backlog_memo["order"] = (time.monotonic() - routing.BACKLOG_READ_TTL_SECONDS - 1, [("a", 0), ("b", 0)])

    class _Session:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    first = await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    second = await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    # The held order answers both reads with no wait; one refresh runs behind them.
    assert first["a"]["position"] == 1 and second["a"]["position"] == 1
    assert len(routing._backlog_refresh) == 1
    await asyncio.sleep(0)
    assert calls == [1]
    gate.set()
    await asyncio.gather(*list(routing._backlog_refresh))
    fresh = await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    assert fresh["a"]["position"] == 2
    assert calls == [1]


async def test_an_order_past_the_stale_window_is_read_on_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    gate.set()
    calls = _slow_backlog(monkeypatch, ["b", "a"], gate)
    routing._backlog_memo["order"] = (time.monotonic() - routing.BACKLOG_STALE_SECONDS - 1, [("a", 0)])
    places = await routing.catch_up_places(object(), ["a"])  # type: ignore[arg-type]
    assert places["a"]["position"] == 2
    assert calls == [1]
    assert routing._backlog_refresh == set()


async def test_a_failed_shared_read_reaches_every_waiter_and_is_not_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    calls: list[int] = []

    async def broken(*_a: Any, **_k: Any) -> Any:
        calls.append(1)
        await gate.wait()
        raise RuntimeError("down")

    monkeypatch.setattr(routing, "plan_catch_up_asks", broken)
    pages = [asyncio.create_task(routing.catch_up_places(object(), ["a"])) for _ in range(3)]  # type: ignore[arg-type]
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*pages) == [{}, {}, {}]
    assert calls == [1]
    assert routing._backlog_memo == {} and routing._backlog_inflight == {}


async def test_a_cancelled_page_does_not_cancel_the_shared_read(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    calls = _slow_backlog(monkeypatch, ["a"], gate)
    owner = asyncio.create_task(routing.catch_up_places(object(), ["a"]))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    waiter = asyncio.create_task(routing.catch_up_places(object(), ["a"]))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter
    gate.set()
    assert (await owner)["a"]["position"] == 1
    assert calls == [1]
