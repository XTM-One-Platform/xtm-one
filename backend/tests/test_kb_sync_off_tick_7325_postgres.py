# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#7325 on PostgreSQL: due knowledge base syncs run off the tick, two at most at once, each source once."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app import worker
from app.models.knowledge_base import KBSyncSource, KnowledgeBase
from app.services import agentic_gate, background_role
from app.services import kb_sync_scheduler as scheduler
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


class _Syncs:
    """The outside reads of the syncs: each waits for :attr:`release`."""

    def __init__(self, sessions: Any) -> None:
        self.sessions = sessions
        self.release = asyncio.Event()
        self.read: list[str] = []
        self.running = self.most = 0
        self.worker_lives = True
        self.queued: list[Any] = []

    async def enqueue(self, job: Any) -> Any:
        if job.key in {other.key for other in self.queued}:
            return None
        self.queued.append(job)
        return job

    async def outside(self, *, source_id: str, **_kw: Any) -> tuple[list[str], int]:
        self.read.append(source_id)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.release.wait()
        finally:
            self.running -= 1
        return [], 0

    async def sources(self, count: int, **over: Any) -> list[str]:
        """*count* due sources, the first one due the longest."""
        now = datetime.now(UTC)
        async with self.sessions() as db:
            kb = KnowledgeBase(id=uuid.uuid4(), name="KB")
            db.add(kb)
            await db.flush()
            rows = [
                KBSyncSource(
                    knowledge_base_id=kb.id,
                    source_type="github_public",
                    sync_interval="6h",
                    enabled=True,
                    config={},
                    last_synced_at=now - timedelta(days=9, minutes=-n),
                    **over,
                )
                for n in range(count)
            ]
            db.add_all(rows)
            await db.commit()
            return [str(row.id) for row in rows]

    async def tick(self) -> int:
        async with self.sessions() as db:
            return await scheduler.process_scheduled_kb_syncs(db)

    async def row(self, source_id: str) -> KBSyncSource:
        async with self.sessions() as db:
            found: KBSyncSource = await db.get_one(KBSyncSource, uuid.UUID(source_id))
            return found

    async def until_read(self, count: int) -> None:
        async with asyncio.timeout(10):
            while len(self.read) < count:
                await asyncio.sleep(0.02)

    async def local_syncs_ended(self) -> None:
        async with asyncio.timeout(20):
            while scheduler._LOCAL_SYNCS:
                await asyncio.sleep(0.02)


@pytest.fixture
async def syncs(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Syncs]:
    async with scratch_database("kbsync7325", tables=ALL_TABLES, extensions=("vector",)) as db:
        built = _Syncs(db.sessions)

        async def web_runs() -> bool:
            return not built.worker_lives

        async def licensed(*_a: Any, **_k: Any) -> None:
            return None

        monkeypatch.setattr(worker, "queue", built)
        monkeypatch.setattr(background_role, "web_runs_background_work", web_runs)
        monkeypatch.setattr(agentic_gate, "agentic_refusal", licensed)
        monkeypatch.setattr(scheduler, "_run_sync_in_isolated_session", built.outside)
        monkeypatch.setattr(scheduler, "_LOCAL_SYNCS", {})
        yield built
        built.release.set()
        await built.local_syncs_ended()


async def test_the_tick_queues_the_longest_due_and_never_more_than_two(syncs: _Syncs) -> None:
    ids = await syncs.sources(5)
    assert await syncs.tick() == 2
    assert [job.kwargs["source_id"] for job in syncs.queued] == ids[:2]
    assert {job.function for job in syncs.queued} == {"kb_sync_source_job"}
    assert syncs.queued[0].timeout > scheduler._kb_sync_timeout_secs()
    # Not started yet when the next tick reads the schedule: queued once.
    assert await syncs.tick() == 0
    assert len(syncs.queued) == 2 and syncs.read == []


async def test_with_no_worker_a_slow_sync_never_holds_the_tick(syncs: _Syncs) -> None:
    syncs.worker_lives = False
    ids = await syncs.sources(3)
    started = time.monotonic()
    assert await syncs.tick() == 2
    assert time.monotonic() - started < 5
    await syncs.until_read(2)
    assert await syncs.tick() == 0
    # One ends: the next due source starts without waiting for a tick.
    syncs.release.set()
    await syncs.until_read(3)
    await syncs.local_syncs_ended()
    assert sorted(syncs.read) == sorted(ids) and syncs.most == 2
    assert {(await syncs.row(i)).last_sync_status for i in ids} == {"success"}


async def test_two_replicas_sync_a_source_once(syncs: _Syncs) -> None:
    [source] = await syncs.sources(1)
    both = [asyncio.create_task(scheduler.run_scheduled_sync(source)) for _ in range(2)]
    await syncs.until_read(1)
    await asyncio.wait(both, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    syncs.release.set()
    await asyncio.gather(*both)
    # Queued again after it ran: no longer due.
    await scheduler.run_scheduled_sync(source)
    assert syncs.read == [source]


async def test_jobs_of_several_workers_share_the_two_slots(syncs: _Syncs) -> None:
    ids = await syncs.sources(5)
    jobs = [asyncio.create_task(scheduler.run_scheduled_sync(i)) for i in ids]
    await syncs.until_read(2)
    async with asyncio.timeout(10):
        while sum(job.done() for job in jobs) < 3:
            await asyncio.sleep(0.02)
    syncs.release.set()
    await asyncio.gather(*jobs)
    assert len(syncs.read) == 2 and syncs.most == 2


async def test_a_source_disabled_after_it_was_queued_is_not_synced(syncs: _Syncs) -> None:
    [source] = await syncs.sources(1)
    async with syncs.sessions() as db:
        (await db.get(KBSyncSource, uuid.UUID(source))).enabled = False
        await db.commit()
    await scheduler.run_scheduled_sync(source)
    assert syncs.read == []


async def test_a_source_nobody_can_read_holds_no_slot(syncs: _Syncs) -> None:
    async with syncs.sessions() as db:
        kb = KnowledgeBase(id=uuid.uuid4(), name="Orphan")
        db.add(kb)
        await db.flush()
        for _ in range(2):
            db.add(KBSyncSource(knowledge_base_id=kb.id, source_type="notion", sync_interval="6h", config={}))
        await db.commit()
    [source] = await syncs.sources(1)
    assert await syncs.tick() == 1
    assert [job.kwargs["source_id"] for job in syncs.queued] == [source]


async def test_a_sync_whose_worker_restarted_is_retried(syncs: _Syncs) -> None:
    [source] = await syncs.sources(1)
    await syncs.tick()
    job = asyncio.create_task(scheduler.run_scheduled_sync(source))
    await syncs.until_read(1)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert (await syncs.row(source)).last_sync_status == "syncing"
    silent = datetime.now(UTC) - timedelta(days=2)
    async with syncs.sessions() as db:
        row = await db.get(KBSyncSource, uuid.UUID(source))
        row.sync_heartbeat_at = row.last_synced_at = silent
        await db.commit()
    async with syncs.sessions() as db:
        assert await scheduler.reset_stale_syncs(db) == 1
        await db.commit()
    assert await syncs.tick() == 0, "the retry delay is kept"
    async with syncs.sessions() as db:
        (await db.get(KBSyncSource, uuid.UUID(source))).sync_next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    # The killed worker's job still holds its own key: the retry is queued beside it.
    assert await syncs.tick() == 1
    syncs.release.set()
    await scheduler.run_scheduled_sync(source)
    assert (await syncs.row(source)).last_sync_status == "success"


async def test_the_worker_job_runs_the_sync_and_skips_it_without_ai(
    syncs: _Syncs, monkeypatch: pytest.MonkeyPatch
) -> None:
    [source] = await syncs.sources(1)
    syncs.release.set()
    off = True

    async def skip(_job: str, _subject: str) -> bool:
        return off

    monkeypatch.setattr(worker, "_skip_because_ai_is_disabled", skip)
    await worker.kb_sync_source_job({}, source_id=source)
    assert syncs.read == []
    off = False
    await worker.kb_sync_source_job({}, source_id=source)
    assert syncs.read == [source]
    registered: Any = worker.settings["functions"]
    assert worker.kb_sync_source_job in registered
