# SPDX-License-Identifier: Apache-2.0

"""A cached matcher stack or OpenCTI read is decoded once per write on a worker (#4152).

On ctem.one (build f0312d2) a cached source read still spent 0.9 to 2.3 s in its stack step and
2.8 s serving a stale OpenCTI read: both decoded a large JSON value on the event loop at every
read. The writer now sets a ``:gen`` marker beside the value; a reader keeps the decoded value
until the marker changes and decodes off the loop.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.ctem.cases import cases_source as source


class _CountingRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.value_reads: dict[str, int] = {}

    async def get(self, key: str) -> Any:
        if not key.endswith(":gen"):
            self.value_reads[key] = self.value_reads.get(key, 0) + 1
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


@pytest.mark.asyncio
async def test_a_stored_stack_is_decoded_once_until_it_is_written_again() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-decode-once:1"
    await source._store_stack(redis, key, [{"label": "Chrome"}])

    first = await source._cached_stack(redis, key)
    second = await source._cached_stack(redis, key)
    assert first == second == [{"label": "Chrome"}]
    assert redis.value_reads[key] == 1  # the second read only checked the marker
    assert first is not second  # each caller gets a list of its own

    await source._store_stack(redis, key, [{"label": "Firefox"}])
    await source._cached_stack(redis, key)  # the held stack answers, the new one decodes behind
    task = source._DECODING.get(key)
    assert task is not None
    await task
    assert await source._cached_stack(redis, key) == [{"label": "Firefox"}]
    assert redis.value_reads[key] == 2


@pytest.mark.asyncio
async def test_a_refresh_writing_the_same_stack_keeps_it_decoded() -> None:
    # ctem.one 45f4821: each 300 s refresh wrote a new marker for an unchanged stack, so the
    # next read of every pod decoded it again, 2.1 to 2.8 s of the stack step.
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-same-value:1"
    await source._store_stack(redis, key, [{"label": "Chrome"}])
    marker = redis.data[f"{key}:gen"]
    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]

    await source._store_stack(redis, key, [{"label": "Chrome"}])
    assert redis.data[f"{key}:gen"] == marker
    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]
    assert redis.value_reads[key] == 1


@pytest.mark.asyncio
async def test_a_value_without_a_marker_is_decoded_at_each_read() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-no-marker:1"
    redis.data[key] = '[{"label": "Chrome"}]'

    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]
    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]
    assert redis.value_reads[key] == 2


@pytest.mark.asyncio
async def test_an_invalid_value_is_never_kept() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-invalid:1"
    redis.data[key] = "not json"
    redis.data[f"{key}:gen"] = "g1"

    assert await source._cached_stack(redis, key) is None
    assert key not in source._DECODED


@pytest.mark.asyncio
async def test_a_stored_opencti_read_is_decoded_once_until_it_is_written_again() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:opencti-read:test-decode-once"
    await source._store_opencti_read(redis, key, source.OpenCtiRead([], True))

    first = await source._cached_opencti_read(redis, key)
    second = await source._cached_opencti_read(redis, key)
    assert first is not None and second is not None
    assert first.complete and second.complete
    assert first.issues is not second.issues
    assert redis.value_reads[key] == 1

    await source._store_opencti_read(redis, key, source.OpenCtiRead([], False))
    third = await source._cached_opencti_read(redis, key)
    assert third is not None and third.complete is False
    assert redis.value_reads[key] == 2


@pytest.mark.asyncio
async def test_the_decoded_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_DECODED", {})
    redis = _CountingRedis()
    for n in range(source._DECODED_MAX + 5):
        await source._store_stack(redis, f"ctem:cases:matcher-stack:v3:test-bound-{n}:0", [{"n": n}])
        await source._cached_stack(redis, f"ctem:cases:matcher-stack:v3:test-bound-{n}:0")
    assert len(source._DECODED) == source._DECODED_MAX
    assert "ctem:cases:matcher-stack:v3:test-bound-0:0" not in source._DECODED


@pytest.mark.asyncio
async def test_a_new_state_replaces_the_older_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    # #6299: the matcher stack's key moves with every write of the software store: each state stayed decoded.
    monkeypatch.setattr(source, "_DECODED", {})
    redis = _CountingRedis()
    other = "ctem:cases:matcher-stack:v3:other-organization:1"
    await source._store_stack(redis, other, [{"n": 0}])
    await source._cached_stack(redis, other)
    for n in range(10):
        key = f"ctem:cases:matcher-stack:v3:organization:{n}"
        await source._store_stack(redis, key, [{"n": n}])
        assert await source._cached_stack(redis, key) == [{"n": n}]
    assert list(source._DECODED) == [
        other,
        "ctem:cases:matcher-stack:v3:organization:8",
        "ctem:cases:matcher-stack:v3:organization:9",
    ]


@pytest.mark.asyncio
async def test_two_sets_of_ids_are_two_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    # The last part of a by-id read names other members, never a newer state: none replaces another.
    monkeypatch.setattr(source, "_DECODED", {})
    redis = _CountingRedis()
    keys = [f"ctem:cases:opencti-by-id:v1:user:url:{n}" for n in range(5)]
    for key in keys:
        await source._store_opencti_read(redis, key, source.OpenCtiRead([], True))
        await source._cached_opencti_read(redis, key)
    assert list(source._DECODED) == keys


@pytest.mark.asyncio
async def test_a_new_stack_marker_is_decoded_in_the_background_while_the_held_stack_answers() -> None:
    # ctem.one 74215c3: every stack rebuild (a new marker every 5.5 min) made the next view of
    # each pod decode the 7,686-entry stack on the request path, 1.0 to 3.3 s of its stack step.
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-serve-held:1"
    await source._store_stack(redis, key, [{"label": "Chrome"}])
    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]

    await source._store_stack(redis, key, [{"label": "Firefox"}])
    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]  # the held one answers
    task = source._DECODING.get(key)
    assert task is not None
    await task
    assert await source._cached_stack(redis, key) == [{"label": "Firefox"}]
    assert redis.value_reads[key] == 2  # the background decode alone read the new value


@pytest.mark.asyncio
async def test_one_background_decode_per_key() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-one-decode:1"
    await source._store_stack(redis, key, [{"label": "Chrome"}])
    await source._cached_stack(redis, key)
    await source._store_stack(redis, key, [{"label": "Firefox"}])

    await source._cached_stack(redis, key)
    first = source._DECODING.get(key)
    await source._cached_stack(redis, key)
    assert source._DECODING.get(key) is first
    assert first is not None
    await first
    await asyncio.sleep(0)  # the done callback runs on the next loop turn
    assert key not in source._DECODING


@pytest.mark.asyncio
async def test_a_first_read_without_a_held_stack_decodes_inline() -> None:
    redis = _CountingRedis()
    key = "ctem:cases:matcher-stack:v2:test-first-inline:1"
    await source._store_stack(redis, key, [{"label": "Chrome"}])
    source._DECODED.pop(key, None)

    assert await source._cached_stack(redis, key) == [{"label": "Chrome"}]
    assert key not in source._DECODING


@pytest.mark.asyncio
async def test_an_opencti_read_with_a_new_marker_is_decoded_inline() -> None:
    # The OpenCTI read keeps its own stale rules: a new marker is never answered by the old value.
    redis = _CountingRedis()
    key = "ctem:cases:opencti-read:test-inline-new-marker"
    await source._store_opencti_read(redis, key, source.OpenCtiRead([], True))
    await source._cached_opencti_read(redis, key)
    await source._store_opencti_read(redis, key, source.OpenCtiRead([], False))

    found = await source._cached_opencti_read(redis, key)
    assert found is not None and found.complete is False
    assert key not in source._DECODING
