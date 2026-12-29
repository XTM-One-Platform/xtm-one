# SPDX-License-Identifier: Apache-2.0

"""The matcher stack is kept warm by the CTEM passes, never computed on a view build (#4152).

On ctem.one a view build that found no cached stack (a cold pod, a new profile version, an hour
without a viewer) computed it inline in 4 to 15 s. ``warm_matcher_stack`` starts the background
refresh whenever the stack is not fresh, from the ``matcher stack warm-up`` pass.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session
from app.services.ctem.scheduling import background_passes as passes


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


class _Session:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    row = SimpleNamespace(organization_id=uuid.uuid4(), version=7)

    async def identity(_db: Any, _client: Any) -> Any:
        return (row.organization_id, row.version)  # the store generation stands in the version (#6276)

    monkeypatch.setattr(source, "_matcher_stack_identity", identity)
    monkeypatch.setattr(own_session, "open_session", _Session)
    return row


def _wire(monkeypatch: pytest.MonkeyPatch, redis: _FakeRedis | None, stack: list[dict[str, Any]]) -> list[int]:
    calls = [0]

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        calls[0] += 1
        return stack

    async def client() -> Any:
        return redis

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    return calls


@pytest.mark.asyncio
async def test_a_cold_stack_is_computed_by_the_warm_up_and_a_build_then_reads_it(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    redis = _FakeRedis()
    calls = _wire(monkeypatch, redis, [{"label": "Chrome"}])
    key = source._matcher_stack_key(org.organization_id, 7)

    assert await source.warm_matcher_stack() is True
    await source._MATCHER_STACK_REFRESHES[key]
    assert calls[0] == 1
    assert f"{key}:fresh" in redis.data
    assert f"{key}:lock" not in redis.data
    # The view build finds the stack: no computation on the request path.
    assert await source._matcher_stack(None) == [{"label": "Chrome"}]  # type: ignore[arg-type]
    assert calls[0] == 1


@pytest.mark.asyncio
async def test_a_fresh_stack_is_left_alone(monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace) -> None:
    redis = _FakeRedis()
    calls = _wire(monkeypatch, redis, [{"label": "New"}])
    key = source._matcher_stack_key(org.organization_id, 7)
    redis.data[key] = '[{"label": "Chrome"}]'
    redis.data[f"{key}:fresh"] = "1"

    assert await source.warm_matcher_stack() is False
    assert key not in source._MATCHER_STACK_REFRESHES
    assert calls[0] == 0


@pytest.mark.asyncio
async def test_a_stack_another_pod_computes_is_not_computed_twice(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    redis = _FakeRedis()
    calls = _wire(monkeypatch, redis, [{"label": "Chrome"}])
    key = source._matcher_stack_key(org.organization_id, 7)
    redis.data[f"{key}:lock"] = "1"

    assert await source.warm_matcher_stack() is True
    await source._MATCHER_STACK_REFRESHES[key]
    assert calls[0] == 0
    assert redis.data[f"{key}:lock"] == "1"  # the other pod's lock is never released here


@pytest.mark.asyncio
async def test_without_redis_or_profile_nothing_is_started(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    calls = _wire(monkeypatch, None, [{"label": "Chrome"}])
    assert await source.warm_matcher_stack() is False

    async def no_organization(_db: Any, _client: Any) -> Any:
        return None

    monkeypatch.setattr(source, "_matcher_stack_identity", no_organization)
    _wire(monkeypatch, _FakeRedis(), [])
    assert await source.warm_matcher_stack() is False
    assert calls[0] == 0


@pytest.mark.asyncio
async def test_the_warm_up_pass_starts_the_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[bool] = []

    async def warm() -> bool:
        started.append(True)
        return True

    monkeypatch.setattr(source, "warm_matcher_stack", warm)
    await passes._matcher_stack_warm(0.0)
    assert started == [True]
    assert ("matcher stack warm-up", passes._matcher_stack_warm) in passes.PASSES
