"""#3164: the cases list and the case read keep background work off the request.

1. The list read starts the page-open recompute check without awaiting it (phase ``refresh``,
   ~105 ms of every list read on ctem.one): ``start_refresh_on_open`` returns a task at once.
2. A case read that answers from a scoped or older view starts the whole-view build with a delay,
   so the build no longer holds the web loop while that read's detail phases run.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.services.ctem.cases import cases_refresh as refresh
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as view_of


@pytest.mark.asyncio
async def test_the_list_starts_the_page_open_check_without_waiting_on_it(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    seen: list[str] = []

    async def slow_check(db: Any, *, organization_id: Any, user_id: str, vertical: str) -> bool:
        await gate.wait()
        seen.append(user_id)
        return False

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(refresh, "refresh_on_open", slow_check)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    task = refresh.start_refresh_on_open(uuid.uuid4(), "u-1", "cyber")
    # Returned before the check ran: the list read never waits on it.
    assert not task.done() and seen == []
    gate.set()
    await task
    assert seen == ["u-1"]


@pytest.mark.asyncio
async def test_a_failing_page_open_check_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(db: Any, **_kw: Any) -> bool:
        raise RuntimeError("redis down")

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(refresh, "refresh_on_open", broken)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    await refresh.start_refresh_on_open(uuid.uuid4(), "u-1", "cyber")


@pytest.mark.asyncio
async def test_a_case_read_build_waits_before_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def _redis() -> Any:
        started.append("build")
        return None

    monkeypatch.setattr(view_generation, "redis", _redis)

    async def product_view(db: Any, user_id: str, vertical: str, **_kw: Any) -> Any:
        return None

    monkeypatch.setattr(view_of, "_product_view", product_view)

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    task = view_of._revalidate("u-delay", "cyber", "9", delay=0.05)
    assert task is not None
    await asyncio.sleep(0.01)
    # Still waiting: the read that started it answers first.
    assert started == []
    await task
    assert started == ["build"]


@pytest.mark.asyncio
async def test_a_list_read_wakes_a_build_still_in_its_case_read_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of #3240: a list read joining a delayed build must not wait out the delay (2 s list wait)."""
    started: list[str] = []

    async def _redis() -> Any:
        started.append("build")
        return None

    async def product_view(db: Any, user_id: str, vertical: str, **_kw: Any) -> Any:
        return None

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(view_generation, "redis", _redis)
    monkeypatch.setattr(view_of, "_product_view", product_view)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session())
    delayed = view_of._revalidate("u-wake", "cyber", "9", delay=30.0)
    joined = view_of._revalidate("u-wake", "cyber", "9")
    assert joined is delayed and joined is not None
    await asyncio.wait_for(joined, timeout=1.0)
    assert started == ["build"] and view_of._build_wakes == {}


def test_the_case_read_delay_is_short_and_positive() -> None:
    assert 0 < view_of.CASE_READ_BUILD_DELAY_SECONDS <= 10
