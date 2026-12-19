# SPDX-License-Identifier: Apache-2.0

"""#6248: matcher_software reads the estate once per organization and TTL, shared by concurrent callers.

On ctem.one the OS-family join of :func:`software_store.matcher_software` was the most frequent
statement timing out on the database primary: the scope gate of every pass and request asked
the same answer again. These tests pin the cache, the in-flight sharing, the invalidation by the
writers and that a failed read is never cached nor answered as an empty list.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.services.inventory import software_store

ORG = uuid.uuid4()
OTHER = uuid.uuid4()


def _answer(product: str = "Edge") -> list[dict[str, Any]]:
    return [{"vendor": "Microsoft", "product": product, "cpe": "", "purl": "", "versions": ["120"], "os_families": []}]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, bool, bool]]:
    calls: list[tuple[uuid.UUID, bool, bool]] = []

    async def _read(_db: Any, organization_id: uuid.UUID, *, versions: bool, os_families: bool) -> list[dict[str, Any]]:
        calls.append((organization_id, versions, os_families))
        await asyncio.sleep(0)
        return _answer()

    monkeypatch.setattr(software_store, "_read_matcher_software", _read)
    return calls


async def test_a_second_call_reuses_the_answer(reads):
    first = await software_store.matcher_software(None, ORG)
    second = await software_store.matcher_software(None, ORG)
    assert first == second == _answer()
    assert len(reads) == 1


async def test_statement_count_is_independent_of_the_number_of_callers(reads):
    """Twenty concurrent readers (passes and requests) cost one read, not twenty."""
    answers = await asyncio.gather(*(software_store.matcher_software(None, ORG) for _ in range(20)))
    assert all(a == _answer() for a in answers)
    assert len(reads) == 1


async def test_the_key_holds_the_organization_and_the_flags(reads):
    await software_store.matcher_software(None, ORG)
    await software_store.matcher_software(None, ORG, os_families=False)
    await software_store.matcher_software(None, OTHER)
    assert len(reads) == 3


async def test_a_caller_changing_its_answer_never_changes_the_cache(reads):
    mine = await software_store.matcher_software(None, ORG)
    mine[0]["versions"].append("999")
    mine.append({"vendor": "x"})
    assert await software_store.matcher_software(None, ORG) == _answer()


async def test_the_answer_expires(reads, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(software_store, "MATCHER_CACHE_TTL_SECONDS", -1.0)
    await software_store.matcher_software(None, ORG)
    await software_store.matcher_software(None, ORG)
    assert len(reads) == 2


async def test_invalidation_drops_only_that_organization(reads):
    await software_store.matcher_software(None, ORG)
    await software_store.matcher_software(None, OTHER)
    software_store.invalidate_matcher_cache(ORG)
    await software_store.matcher_software(None, ORG)
    await software_store.matcher_software(None, OTHER)
    assert [r[0] for r in reads] == [ORG, OTHER, ORG]


async def test_a_read_overtaken_by_a_write_is_not_cached(monkeypatch: pytest.MonkeyPatch):
    calls = 0

    async def _read(_db: Any, _org: uuid.UUID, *, versions: bool, os_families: bool) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        software_store.invalidate_matcher_cache(ORG)  # a writer committed while this read ran
        return _answer()

    monkeypatch.setattr(software_store, "_read_matcher_software", _read)
    await software_store.matcher_software(None, ORG)
    await software_store.matcher_software(None, ORG)
    assert calls == 2


async def test_a_caller_after_a_write_never_joins_the_read_in_flight(monkeypatch: pytest.MonkeyPatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _read(_db: Any, _org: uuid.UUID, *, versions: bool, os_families: bool) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
            return _answer("Before")
        return _answer("After")

    monkeypatch.setattr(software_store, "_read_matcher_software", _read)
    first = asyncio.create_task(software_store.matcher_software(None, ORG))
    await started.wait()
    software_store.invalidate_matcher_cache(ORG)  # a writer committed while the first read ran
    late = await software_store.matcher_software(None, ORG)
    release.set()
    early = await first
    assert calls == 2
    assert late[0]["product"] == "After"
    assert early[0]["product"] == "Before"


async def test_a_failed_read_fails_every_waiter_and_is_not_cached(monkeypatch: pytest.MonkeyPatch):
    """No hidden failure: a timeout reaches every caller, never an empty software list."""
    gate = asyncio.Event()
    calls = 0

    async def _read(_db: Any, _org: uuid.UUID, *, versions: bool, os_families: bool) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
            raise TimeoutError("statement timeout")
        return _answer()

    monkeypatch.setattr(software_store, "_read_matcher_software", _read)
    first = asyncio.create_task(software_store.matcher_software(None, ORG))
    await asyncio.sleep(0)
    second = asyncio.create_task(software_store.matcher_software(None, ORG))
    await asyncio.sleep(0)
    gate.set()
    for task in (first, second):
        with pytest.raises(TimeoutError):
            await task
    assert not software_store._matcher_inflight
    assert await software_store.matcher_software(None, ORG) == _answer()
    assert calls == 2


async def test_a_cancelled_reader_lets_its_waiter_read_itself(monkeypatch: pytest.MonkeyPatch):
    gate = asyncio.Event()
    calls = 0

    async def _read(_db: Any, _org: uuid.UUID, *, versions: bool, os_families: bool) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
        return _answer()

    monkeypatch.setattr(software_store, "_read_matcher_software", _read)
    first = asyncio.create_task(software_store.matcher_software(None, ORG))
    await asyncio.sleep(0)
    second = asyncio.create_task(software_store.matcher_software(None, ORG))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == _answer()
    assert calls == 2


async def test_every_writer_of_the_store_invalidates(monkeypatch: pytest.MonkeyPatch):
    """sync, create, update, delete, attach and detach each drop the cached answer first."""
    import inspect

    for name in (
        "sync_software",
        "create_software",
        "update_software",
        "delete_software",
        "attach_software",
        "detach_software",
    ):
        source = inspect.getsource(getattr(software_store, name))
        assert "_invalidate_for_write(db, organization_id)" in source, name
