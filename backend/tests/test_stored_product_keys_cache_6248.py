# SPDX-License-Identifier: Apache-2.0

"""#6248: the distinct stored product keys are read once per organization and TTL.

``SELECT DISTINCT product_key`` over every installation timed out on the ctem.one primary,
read again by the cases list and the CVE matcher (``ctem_case_versions._covered_product_keys``)
for the same answer. These tests pin the cache, the in-flight sharing, the drop by the writers'
invalidation and that a failed read is never cached nor answered as an empty tuple.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as cv
from app.services.inventory import software_store

ORG = uuid.uuid4()
OTHER = uuid.uuid4()


class _Result:
    def __init__(self, keys: list[str | None]) -> None:
        self._keys = keys

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[str | None]:
        return self._keys


class _Db:
    """A session answering the distinct read; counts the statements it ran."""

    def __init__(self, keys: list[str | None], *, fail: bool = False, gate: asyncio.Event | None = None) -> None:
        self.keys = keys
        self.fail = fail
        self.gate = gate
        self.statements = 0

    async def execute(self, _statement: Any) -> _Result:
        self.statements += 1
        if self.gate is not None:
            await self.gate.wait()
        await asyncio.sleep(0)
        if self.fail:
            raise TimeoutError("canceling statement due to statement timeout")
        return _Result(list(self.keys))


async def test_one_read_per_organization_sorted_and_deduplicated():
    db = _Db(["edge", "chrome", None, "edge"])
    assert await software_store.stored_product_keys(db, ORG) == ("chrome", "edge")
    assert await software_store.stored_product_keys(db, ORG) == ("chrome", "edge")
    assert db.statements == 1
    other = _Db(["nginx"])
    assert await software_store.stored_product_keys(other, OTHER) == ("nginx",)
    assert other.statements == 1


async def test_concurrent_callers_share_one_read():
    db = _Db(["edge"])
    answers = await asyncio.gather(*(software_store.stored_product_keys(db, ORG) for _ in range(20)))
    assert all(a == ("edge",) for a in answers)
    assert db.statements == 1


async def test_a_writer_invalidation_drops_the_answer():
    db = _Db(["edge"])
    await software_store.stored_product_keys(db, ORG)
    db.keys = ["edge", "firefox"]
    software_store.invalidate_matcher_cache(ORG)
    assert await software_store.stored_product_keys(db, ORG) == ("edge", "firefox")
    assert db.statements == 2


async def test_a_read_overtaken_by_a_write_is_not_cached():
    gate = asyncio.Event()
    db = _Db(["edge"], gate=gate)
    first = asyncio.create_task(software_store.stored_product_keys(db, ORG))
    await asyncio.sleep(0)
    software_store.invalidate_matcher_cache(ORG)  # a writer committed while the read ran
    gate.set()
    assert await first == ("edge",)
    db.gate = None
    await software_store.stored_product_keys(db, ORG)
    assert db.statements == 2


async def test_a_failed_read_is_not_cached_and_fails_every_waiter():
    db = _Db(["edge"], fail=True)
    results = await asyncio.gather(
        *(software_store.stored_product_keys(db, ORG) for _ in range(3)), return_exceptions=True
    )
    assert all(isinstance(r, TimeoutError) for r in results)
    assert db.statements == 1
    assert not software_store._product_keys_inflight
    db.fail = False
    assert await software_store.stored_product_keys(db, ORG) == ("edge",)


async def test_the_covered_keys_read_goes_through_the_cache():
    db = _Db(["google chrome", "nginx"])
    first = await cv._covered_product_keys(db, ORG, ["Google Chrome"])
    second = await cv._covered_product_keys(db, ORG, ["nginx"])
    assert "google chrome" in first
    assert "nginx" in second
    assert db.statements == 1


@pytest.fixture(autouse=True)
def _fresh() -> None:
    software_store.invalidate_matcher_cache()
