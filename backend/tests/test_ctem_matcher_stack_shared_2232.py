# SPDX-License-Identifier: Apache-2.0
"""#2232: the matcher stack is computed once per organization and shared, the inventory read is indexed."""

from __future__ import annotations

import asyncio
import random
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import vulnerability_reads
from app.services import background_role
from app.services.ctem.assets import case_versions as cv
from app.services.ctem.assets import product_keys
from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import own_session
from app.services.organization import profile as org_context


def _sql_rule(stored: list[str], labels: list[str]) -> list[str]:
    """What the former ``product_key IN keys OR product_key LIKE '% key'`` read selected."""
    out = set()
    for label in labels:
        keys = product_keys.product_keys(label)
        if not keys:
            continue
        for key in stored:
            if key in keys or key.endswith(" " + keys[0]):
                out.add(key)
    return sorted(out)


def test_matching_product_keys_selects_what_the_like_read_selected() -> None:
    rng = random.Random(7)  # noqa: S311 - seeded test data, not crypto
    words = ["google", "llc", "chrome", "microsoft", "windows", "edge", "webview2", "mozilla", "firefox", "oracle"]
    stored = list({" ".join(rng.choice(words) for _ in range(rng.randint(1, 4))) for _ in range(3000)})
    labels = [
        "Google Chrome",
        "Chrome",
        "Microsoft Windows",
        "Firefox",
        "Mozilla Firefox",
        "Oracle",
        "",
        "Edge WebView2",
    ]
    assert cv.matching_product_keys(stored, labels) == _sql_rule(stored, labels)


class _CountedKey(str):
    """A stored key that counts the comparisons made on it, so linearity is measured without a clock."""

    calls = 0

    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        type(self).calls += 1
        return str.__eq__(self, other)

    def __contains__(self, other: object) -> bool:
        type(self).calls += 1
        return str.__contains__(self, other)  # type: ignore[operator]

    def endswith(self, *args: Any) -> bool:
        type(self).calls += 1
        return str.endswith(self, *args)

    def startswith(self, *args: Any) -> bool:
        type(self).calls += 1
        return str.startswith(self, *args)


def test_matching_product_keys_is_linear() -> None:
    """Comparisons on stored keys stay linear in keys plus labels (a per-label scan would be keys x labels).

    Counted, never timed: a wall-clock bound failed on a loaded CI shard (3.8 s for a 2 s bound).
    """
    stored = [_CountedKey(f"vendor{i % 700} product {i}") for i in range(5000)]
    labels = [f"Product {i}" for i in range(1000)]
    _CountedKey.calls = 0
    matched = cv.matching_product_keys(stored, labels)
    assert len(matched) == 1000
    assert _CountedKey.calls <= 4 * (len(stored) + len(labels))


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
    row = SimpleNamespace(organization_id=uuid.uuid4(), version=3)

    async def current_version(_db: Any, organization_id: Any = None) -> Any:
        return row

    async def identity(_db: Any, _client: Any) -> Any:
        return (row.organization_id, row.version)  # the store generation stands in the version (#6276)

    async def web_runs() -> bool:
        return True  # no worker holds the background work: this process refreshes a stale stack

    monkeypatch.setattr(org_context, "current_version", current_version)
    monkeypatch.setattr(source, "_matcher_stack_identity", identity)
    monkeypatch.setattr(background_role, "web_runs_background_work", web_runs)
    return row


@pytest.mark.asyncio
async def test_concurrent_viewer_builds_compute_the_stack_once(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    redis = _FakeRedis()
    calls = 0

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return [{"label": "Google Chrome", "versions": ["1.0"]}]

    async def client() -> Any:
        return redis

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    stacks = await asyncio.gather(*(source._matcher_stack(None) for _ in range(5)))  # type: ignore[arg-type]
    assert calls == 1
    assert all(s == [{"label": "Google Chrome", "versions": ["1.0"]}] for s in stacks)
    assert source._matcher_stack_key(org.organization_id, 3) in redis.data
    assert f"{source._matcher_stack_key(org.organization_id, 3)}:lock" not in redis.data


@pytest.mark.asyncio
async def test_a_build_waits_for_the_stack_another_pod_computes(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[f"{key}:lock"] = "1"  # another pod holds the computation

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("the stack another pod computes must not be computed again")

    async def client() -> Any:
        return redis

    async def other_pod() -> None:
        await asyncio.sleep(0.1)
        redis.data[key] = '[{"label": "Firefox"}]'

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    monkeypatch.setattr(source, "_MATCHER_STACK_POLL_SECONDS", 0.02)
    stack, _ = await asyncio.gather(source._matcher_stack(None), other_pod())  # type: ignore[arg-type]
    assert stack == [{"label": "Firefox"}]


@pytest.mark.asyncio
async def test_without_redis_the_stack_is_computed(monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace) -> None:
    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"label": "Chrome"}]

    async def client() -> Any:
        return None

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    assert await source._matcher_stack(None) == [{"label": "Chrome"}]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_stale_stack_answers_at_once_and_is_refreshed_in_the_background(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    """#4152: past its fresh window the last stack answers, the next one is computed off the request."""
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[key] = '[{"label": "Old"}]'  # cached, its fresh marker expired
    release = asyncio.Event()
    calls = 0

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        await release.wait()
        return [{"label": "New"}]

    async def client() -> Any:
        return redis

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    monkeypatch.setattr(own_session, "open_session", _Session)
    first, second = await asyncio.gather(source._matcher_stack(None), source._matcher_stack(None))  # type: ignore[arg-type]
    assert first == second == [{"label": "Old"}]  # neither read waited on the computation
    task = source._MATCHER_STACK_REFRESHES[key]
    release.set()
    await task
    assert calls == 1  # one refresh for both reads
    assert await source._matcher_stack(None) == [{"label": "New"}]  # type: ignore[arg-type]
    assert f"{key}:fresh" in redis.data
    assert f"{key}:lock" not in redis.data


@pytest.mark.asyncio
async def test_a_fresh_stack_starts_no_refresh(monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace) -> None:
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[key] = '[{"label": "Chrome"}]'
    redis.data[f"{key}:fresh"] = "1"

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("a fresh stack is never computed again")

    async def client() -> Any:
        return redis

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    assert await source._matcher_stack(None) == [{"label": "Chrome"}]  # type: ignore[arg-type]
    assert key not in source._MATCHER_STACK_REFRESHES


@pytest.mark.asyncio
async def test_a_stale_stack_is_left_to_the_worker_that_holds_the_background_work(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    """#4671: a web pod never recomputes a stale stack while a worker holds the background work."""
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[key] = '[{"label": "Old"}]'  # cached, its fresh marker expired

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("the worker's warm-up pass recomputes it")

    async def client() -> Any:
        return redis

    async def worker_holds_it() -> bool:
        return False

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    monkeypatch.setattr(background_role, "web_runs_background_work", worker_holds_it)
    assert await source._matcher_stack(None) == [{"label": "Old"}]  # type: ignore[arg-type]
    assert key not in source._MATCHER_STACK_REFRESHES


@pytest.mark.asyncio
async def test_the_stack_key_reads_the_version_number_never_the_profile(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    """#4671: the profile JSONB is never loaded to key a cached stack (62 to 414 ms a view on ctem.one)."""
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[key] = '[{"label": "Chrome"}]'
    redis.data[f"{key}:fresh"] = "1"

    async def whole_profile(_db: Any, organization_id: Any = None) -> Any:
        raise AssertionError("the whole profile row is not read for the stack key")

    async def client() -> Any:
        return redis

    monkeypatch.setattr(org_context, "current_version", whole_profile)
    monkeypatch.setattr(source, "_stack_redis", client)
    assert await source._matcher_stack(None) == [{"label": "Chrome"}]  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_stale_stack_another_pod_refreshes_is_not_computed_here(
    monkeypatch: pytest.MonkeyPatch, org: SimpleNamespace
) -> None:
    redis = _FakeRedis()
    key = source._matcher_stack_key(org.organization_id, 3)
    redis.data[key] = '[{"label": "Old"}]'
    redis.data[f"{key}:lock"] = "1"  # another pod refreshes it

    async def compute(_db: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("the stack another pod refreshes is not computed here")

    async def client() -> Any:
        return redis

    monkeypatch.setattr(source, "_compute_matcher_stack", compute)
    monkeypatch.setattr(source, "_stack_redis", client)
    assert await source._matcher_stack(None) == [{"label": "Old"}]  # type: ignore[arg-type]
    await source._MATCHER_STACK_REFRESHES.get(key) or asyncio.sleep(0)
    assert redis.data[f"{key}:lock"] == "1"


@pytest.mark.asyncio
async def test_remediation_batches_are_read_at_once_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4152: the remediation batches overlap, the answers keep the batch order."""
    in_flight = 0
    peak = 0

    async def graphql(_client: Any, _url: str, _headers: Any, query: str, variables: dict[str, Any]) -> Any:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        node = {
            "query": "coa" if query == vulnerability_reads._OCTI_REMEDIATIONS else "fix",
            "first": variables["to"][0],
        }
        return {"stixCoreRelationships": {"edges": [{"node": node}]}}, None

    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    ids = [f"v{i:04d}" for i in range(3 * vulnerability_reads.PAGE)]
    remediations, fixes = await vulnerability_reads._remediations_of(None, "u", {}, ids)  # type: ignore[arg-type]
    assert [r["first"] for r in remediations] == [
        ids[0],
        ids[vulnerability_reads.PAGE],
        ids[2 * vulnerability_reads.PAGE],
    ]
    assert [f["first"] for f in fixes] == [ids[0], ids[vulnerability_reads.PAGE], ids[2 * vulnerability_reads.PAGE]]
    assert peak == 6  # three batches, two reads each, all at once
