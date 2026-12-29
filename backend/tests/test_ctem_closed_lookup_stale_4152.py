# SPDX-License-Identifier: Apache-2.0

"""#4152: a view read serves the OpenCTI closed-member lookup from the viewer's last one."""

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


def _issue(n: int) -> SourceIssue:
    return SourceIssue(source="opencti", external_id=f"v-{n}", name=f"CVE-2026-{n:04d}", cve=f"CVE-2026-{n:04d}")


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    client = _FakeRedis()

    async def stack_redis() -> _FakeRedis:
        return client

    monkeypatch.setattr(source, "_stack_redis", stack_redis)
    return client


def _lookups(answers: list[list[SourceIssue] | None], calls: list[tuple[str, str, list[str]]]) -> Any:
    async def lookup(src: str, cred: tuple[str, dict[str, str]], ids: list[str]) -> Any:
        calls.append((src, cred[1].get("Authorization", ""), sorted(ids)))
        if src == "openaev":
            return [], []
        return answers.pop(0) if answers else None

    return lookup


CREDS: dict[str, tuple[str, dict[str, str]] | None] = {"opencti": ("http://octi", {"Authorization": "Bearer u1"})}


@pytest.mark.asyncio
async def test_a_view_read_serves_the_lookup_fresh_then_stale_while_refreshed_as_the_viewer(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(source, "_lookup_by_id", _lookups([[_issue(1)], []], calls))

    first = source.SourceRead()
    await source._read_closed_members(first, CREDS, ["opencti:v-1"], viewer="u1")
    assert [i.external_id for i in first.closed] == ["v-1"]
    assert len(calls) == 1

    # Fresh: no OpenCTI call, the same answer.
    second = source.SourceRead()
    await source._read_closed_members(second, CREDS, ["opencti:v-1"], viewer="u1")
    assert len(calls) == 1 and [i.external_id for i in second.closed] == ["v-1"]

    # Stale: served at once, refreshed in the background with the viewer's headers.
    key = source.opencti_by_id_key("u1", "http://octi", ["v-1"])
    del redis.data[f"{key}:fresh"]
    third = source.SourceRead()
    await source._read_closed_members(third, CREDS, ["opencti:v-1"], viewer="u1")
    assert [i.external_id for i in third.closed] == ["v-1"]
    refresh = source._OPENCTI_BY_ID_REFRESHES.get(key)
    if refresh is not None:
        await refresh
    assert calls == [("opencti", "Bearer u1", ["v-1"])] * 2
    assert f"{key}:fresh" in redis.data and f"{key}:lock" not in redis.data

    fourth = source.SourceRead()
    await source._read_closed_members(fourth, CREDS, ["opencti:v-1"], viewer="u1")
    assert fourth.closed == []


@pytest.mark.asyncio
async def test_a_failed_lookup_is_never_cached_and_a_case_read_asks_live(
    monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis
) -> None:
    calls: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(source, "_lookup_by_id", _lookups([None, [_issue(2)], [_issue(2)]], calls))

    failed = source.SourceRead()
    await source._read_closed_members(failed, CREDS, ["opencti:v-2"], viewer="u1")
    assert failed.complete is False and redis.data == {}

    # Without a viewer (a case read) the lookup is live every time, never cached.
    for _ in range(2):
        live = source.SourceRead()
        await source._read_closed_members(live, CREDS, ["opencti:v-2"])
        assert [i.external_id for i in live.closed] == ["v-2"]
    assert len(calls) == 3 and redis.data == {}


def test_the_key_is_per_viewer_and_per_id_set() -> None:
    a = source.opencti_by_id_key("u1", "http://octi", ["b", "a"])
    assert a == source.opencti_by_id_key("u1", "http://octi", ["a", "b", "a"])
    assert a != source.opencti_by_id_key("u2", "http://octi", ["a", "b"])
    assert a != source.opencti_by_id_key("u1", "http://octi", ["a"])
    assert a != source.opencti_by_id_key("u1", "http://other", ["a", "b"])
