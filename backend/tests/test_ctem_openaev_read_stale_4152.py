# SPDX-License-Identifier: Apache-2.0

"""#4152: a viewer's OpenAEV findings read is served fresh, then stale while it is refreshed."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source

NOW = datetime(2026, 12, 9, tzinfo=UTC)


class _FakeRedis:
    """The subset of the Redis client the read cache uses, with no expiry."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


class _NoHttp:
    def __init__(self, **_: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: Any) -> None:
        return None


def _finding(n: int) -> SourceIssue:
    return SourceIssue(
        source="openaev",
        external_id=f"f-{n}",
        name=f"CVE-2026-{n:04d}",
        cve=f"CVE-2026-{n:04d}",
        assets=("host-a",),
    )


def _live(answers: list[list[SourceIssue] | None], calls: list[str]) -> Any:
    async def live(client: Any, base_url: str, headers: dict[str, str], now: datetime) -> Any:
        calls.append(headers.get("Authorization", ""))
        return answers.pop(0) if answers else None

    return live


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    client = _FakeRedis()

    async def stack_redis() -> _FakeRedis:
        return client

    monkeypatch.setattr(source, "_stack_redis", stack_redis)
    monkeypatch.setattr("app.services.ctem.cases.cases_source.httpx.AsyncClient", _NoHttp)
    return client


async def _settle(key: str) -> None:
    refresh = source._OPENAEV_READ_REFRESHES.get(key)
    if refresh is not None:
        await refresh


@pytest.mark.asyncio
async def test_a_fresh_read_is_served_and_a_stale_one_refreshed_with_the_viewers_headers(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(source, "_read_openaev", _live([[_finding(1)], [_finding(1), _finding(2)]], calls))
    headers = {"Authorization": "Bearer u1"}
    token = source._stack_viewer.set("u1")
    try:
        first = await source._read_openaev_served(None, "http://aev", headers, NOW)  # type: ignore[arg-type]
        assert [i.external_id for i in first or []] == ["f-1"]

        # Fresh: no OpenAEV call, the same findings, typed as read.
        second = await source._read_openaev_served(None, "http://aev", headers, NOW)  # type: ignore[arg-type]
        assert calls == ["Bearer u1"]
        assert second == first

        # Stale: served at once, refreshed in the background as the same viewer.
        key = source.openaev_read_key("u1", "http://aev")
        del redis.data[f"{key}:fresh"]
        third = await source._read_openaev_served(None, "http://aev", headers, NOW)  # type: ignore[arg-type]
        assert [i.external_id for i in third or []] == ["f-1"]
        await _settle(key)
        assert calls == ["Bearer u1", "Bearer u1"]
        assert f"{key}:fresh" in redis.data and f"{key}:lock" not in redis.data

        fourth = await source._read_openaev_served(None, "http://aev", headers, NOW)  # type: ignore[arg-type]
        assert [i.external_id for i in fourth or []] == ["f-1", "f-2"]
    finally:
        source._stack_viewer.reset(token)


@pytest.mark.asyncio
async def test_a_failed_read_is_never_cached_and_a_failed_refresh_keeps_the_stale_one(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(source, "_read_openaev", _live([None, [_finding(1)], None], calls))
    token = source._stack_viewer.set("u1")
    try:
        assert await source._read_openaev_served(None, "http://aev", {}, NOW) is None  # type: ignore[arg-type]
        assert redis.data == {}

        await source._read_openaev_served(None, "http://aev", {}, NOW)  # type: ignore[arg-type]
        key = source.openaev_read_key("u1", "http://aev")
        del redis.data[f"{key}:fresh"]
        stale = await source._read_openaev_served(None, "http://aev", {}, NOW)  # type: ignore[arg-type]
        await _settle(key)
        assert [i.external_id for i in stale or []] == ["f-1"]
        assert len(calls) == 3
        assert key in redis.data and f"{key}:fresh" not in redis.data
    finally:
        source._stack_viewer.reset(token)


@pytest.mark.asyncio
async def test_each_viewer_has_its_own_read_and_outside_a_viewer_nothing_is_cached(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(source, "_read_openaev", _live([[_finding(n)] for n in range(3)], calls))
    assert await source._read_openaev_served(None, "http://aev", {}, NOW) is not None  # type: ignore[arg-type]
    assert redis.data == {}
    for viewer in ("u1", "u2"):
        token = source._stack_viewer.set(viewer)
        try:
            await source._read_openaev_served(None, "http://aev", {}, NOW)  # type: ignore[arg-type]
        finally:
            source._stack_viewer.reset(token)
    assert len(calls) == 3
    assert {
        k for k in redis.data if k.startswith("ctem:cases:openaev-read:") and not k.endswith((":fresh", ":gen"))
    } == {
        source.openaev_read_key("u1", "http://aev"),
        source.openaev_read_key("u2", "http://aev"),
    }
