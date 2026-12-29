# SPDX-License-Identifier: Apache-2.0

"""#4152: a viewer's whole OpenCTI read is served fresh, then stale while it is refreshed."""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source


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


STACK = [{"name": "product-1", "vendor": "vendor-1"}]


def _issue(n: int) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=f"v-{n}",
        name=f"CVE-2026-{n:04d}",
        cve=f"CVE-2026-{n:04d}",
        product="product-1",
        assets=("host-a",),
        fixed_versions=(("linux", "1.2"),),
    )


def _live(answers: list[source.OpenCtiRead | None], calls: list[str]) -> Any:
    async def live(
        client: Any, base_url: str, headers: dict[str, str], stack: list[dict[str, Any]], key: str | None
    ) -> source.OpenCtiRead | None:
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


@pytest.mark.asyncio
async def test_a_fresh_read_is_served_and_a_stale_one_refreshed_with_the_viewers_headers(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    answers = [source.OpenCtiRead([_issue(1)], True), source.OpenCtiRead([_issue(1), _issue(2)], True)]
    monkeypatch.setattr(source, "_read_opencti_live", _live(answers, calls))
    headers = {"Authorization": "Bearer u1"}
    token = source._stack_viewer.set("u1")
    try:
        first = await source._read_opencti(None, "http://octi", headers, STACK)  # type: ignore[arg-type]
        assert first is not None and [i.external_id for i in first.issues] == ["v-1"]
        assert len(calls) == 1

        # Fresh: no OpenCTI call, the same issues, typed as read.
        second = await source._read_opencti(None, "http://octi", headers, STACK)  # type: ignore[arg-type]
        assert len(calls) == 1
        assert second is not None and second.issues == first.issues and second.complete

        # Stale: served at once, refreshed in the background as the same viewer.
        key = source.opencti_read_key(source.stack_software_key("u1", "http://octi", STACK))
        del redis.data[f"{key}:fresh"]
        third = await source._read_opencti(None, "http://octi", headers, STACK)  # type: ignore[arg-type]
        assert third is not None and [i.external_id for i in third.issues] == ["v-1"]
        refresh = source._OPENCTI_READ_REFRESHES.get(key)
        if refresh is not None:
            await refresh
        assert calls == ["Bearer u1", "Bearer u1"]
        assert f"{key}:fresh" in redis.data and f"{key}:lock" not in redis.data

        fourth = await source._read_opencti(None, "http://octi", headers, STACK)  # type: ignore[arg-type]
        assert fourth is not None and [i.external_id for i in fourth.issues] == ["v-1", "v-2"]
    finally:
        source._stack_viewer.reset(token)


@pytest.mark.asyncio
async def test_a_failed_read_is_never_cached_and_a_failed_refresh_keeps_the_stale_one(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(source, "_read_opencti_live", _live([None], calls))
    token = source._stack_viewer.set("u1")
    try:
        assert await source._read_opencti(None, "http://octi", {}, STACK) is None  # type: ignore[arg-type]
        assert redis.data == {}

        monkeypatch.setattr(source, "_read_opencti_live", _live([source.OpenCtiRead([_issue(1)], False), None], calls))
        await source._read_opencti(None, "http://octi", {}, STACK)  # type: ignore[arg-type]
        key = source.opencti_read_key(source.stack_software_key("u1", "http://octi", STACK))
        del redis.data[f"{key}:fresh"]
        stale = await source._read_opencti(None, "http://octi", {}, STACK)  # type: ignore[arg-type]
        refresh = source._OPENCTI_READ_REFRESHES.get(key)
        if refresh is not None:
            await refresh
        assert stale is not None and stale.complete is False
        assert key in redis.data and f"{key}:fresh" not in redis.data
    finally:
        source._stack_viewer.reset(token)


@pytest.mark.asyncio
async def test_each_viewer_has_its_own_read_and_outside_a_viewer_nothing_is_cached(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[str] = []
    answers = [source.OpenCtiRead([_issue(n)], True) for n in range(3)]
    monkeypatch.setattr(source, "_read_opencti_live", _live(answers, calls))
    assert await source._read_opencti(None, "http://octi", {}, STACK) is not None  # type: ignore[arg-type]
    assert redis.data == {}
    for viewer in ("u1", "u2"):
        token = source._stack_viewer.set(viewer)
        try:
            await source._read_opencti(None, "http://octi", {}, STACK)  # type: ignore[arg-type]
        finally:
            source._stack_viewer.reset(token)
    assert len(calls) == 3
    keys = {k for k in redis.data if k.startswith("ctem:cases:opencti-read:") and k.count(":") == 6}
    assert len(keys) == 2
