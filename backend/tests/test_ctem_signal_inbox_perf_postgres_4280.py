# SPDX-License-Identifier: Apache-2.0

"""The signal inbox drain on a 1M-row backlog on PostgreSQL (#4280): measured, and guarded in CI.

On ctem.one the inbox held 1.16M deliveries and a pass recorded 0 of them. This test builds a
backlog of :data:`BACKLOG` rows on PostgreSQL (``generate_series``, the same claim and object-key
indexes the migration builds), then measures, with the recorders replaced by a fixed-cost stub
(their own cost is guarded by ``test_ctem_signal_inbox_record_cost_4280.py``):

* the claim of a batch at full depth (p50 / p95), on the partial claim index;
* the inbox's own cost per settled delivery (claim, settle, delete) and the sustained drain rate
  of a pass with :func:`ctem_signal_inbox.drain_workers` workers;
* the depth after each pass, which only falls;
* a fresh delivery accepted mid-backlog, recorded in the next pass;
* deliveries no listener can use, settled ``recorded_noop`` without a recording.

The guards are twice the #4280 targets (p95 100 ms per delivery, 200 deliveries/s), so a regression
of the per-delivery cost past 2x fails CI. The measured figures are printed (``-s``) for the PR body.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Table, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.ctem_signal_inbox import CtemSignalInbox
from app.services.ctem.cases import inbox_drain
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

#: Rows in the backlog (#4280 acceptance: a 1M+ fixture). ``CTEM_INBOX_PERF_ROWS`` lowers it for a local loop.
BACKLOG = int(os.environ.get("CTEM_INBOX_PERF_ROWS", "1000000"))
#: The recorders' cost the stub spends per delivery (seconds), inside the #4280 p50 target of 20 ms.
STUB_RECORD_SECONDS = 0.005
#: #4280 targets, guarded at twice their value.
TARGET_P95_SECONDS = 0.100
TARGET_RATE = 200.0
#: One pass's budget: a recording starts only with RECORD_TIMEOUT_SECONDS left, so a pass records for 7 s.
PASS_SECONDS = 12.0


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    table = CtemSignalInbox.__table__
    assert isinstance(table, Table)
    async with scratch_database("ctemsignalinboxperf", tables=[table]) as db:
        yield db.sessions


async def _fill(sessions: async_sessionmaker[AsyncSession], rows: int) -> None:
    """*rows* OpenCTI updates, one minute apart back from two hours ago, a tenth of them repeated objects."""
    async with sessions() as db:
        await db.execute(
            text(
                """
                INSERT INTO ctem_signal_inbox (id, provider, integration_id, event_key, payload, verified,
                                               attempts, created_at, object_key)
                SELECT gen_random_uuid(), 'opencti', 'perf', 'update',
                       json_build_object('data', json_build_object('id', 'indicator--' || g, 'type', 'indicator')),
                       true, 0, now() - interval '2 hours' - (g || ' milliseconds')::interval,
                       CASE WHEN g % 10 = 0 THEN 'perf:update:obj-' || (g % 1000) END
                FROM generate_series(1, :rows) AS g
                """
            ),
            {"rows": rows},
        )
        await db.commit()
        await db.execute(text("ANALYZE ctem_signal_inbox"))
        await db.commit()


async def _depth(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as db:
        return int((await db.execute(select(func.count()).select_from(CtemSignalInbox))).scalar_one())


@pytest.fixture
def _stubbed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Recorders at a fixed cost, gate reads ready, no pre-filter read of the listener tables."""
    seen: dict[str, Any] = {"recorded": []}

    async def record(provider: str, integration_id: str, event_key: str, payload: dict[str, Any], **_k: Any) -> bool:
        started = time.perf_counter()
        await asyncio.sleep(STUB_RECORD_SECONDS)
        seen["recorded"].append((payload.get("data") or {}).get("id"))
        seen.setdefault("record_seconds", []).append(time.perf_counter() - started)
        return True

    async def ready(_deadline: float) -> bool:
        return True

    def noop(provider: str, event_key: str, payload: Any, integration_id: Any, *, verified: bool) -> bool:
        return bool(isinstance(payload, dict) and payload.get("noop"))

    async def no_stamp(*_a: Any, **_k: Any) -> bool:
        return False

    from app.services.ctem.signals import signal_sources as ctem_signal_sources

    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(gate_reads, "cached_reads_ready", ready)
    monkeypatch.setattr(inbox, "settles_as_noop", noop)
    monkeypatch.setattr(ctem_signal_sources, "note_delivery", no_stamp)
    monkeypatch.setattr(inbox, "_record_seconds", inbox.INITIAL_RECORD_SECONDS)
    return seen


async def test_a_1m_backlog_drains_at_a_measured_rate_and_its_depth_only_falls(_stubbed: dict[str, Any]) -> None:
    from app.core.config import settings

    async with _database() as sessions:
        started = time.perf_counter()
        await _fill(sessions, BACKLOG)
        fill_seconds = time.perf_counter() - started

        # The claim at full depth: p50 / p95 of a 200-row batch, each lease given back.
        claims: list[float] = []
        for _ in range(20):
            async with sessions() as db:
                at = time.perf_counter()
                rows = await inbox.claim(db, inbox.DRAIN_BATCH)
                claims.append(time.perf_counter() - at)
                await db.rollback()
            assert len(rows) == inbox.DRAIN_BATCH

        # A fresh delivery accepted mid-backlog, and one no listener can use.
        await inbox.accept("opencti", "perf", "update", {"data": {"id": "indicator--fresh"}}, verified=True)
        await inbox.accept(
            "opencti", "perf", "update", {"data": {"id": "indicator--noop"}, "noop": True}, verified=True
        )

        pool = max(int(settings.ctem_signal_intake_db_pool_size or 1), 4)
        settings_pool = settings.ctem_signal_intake_db_pool_size
        settings.ctem_signal_intake_db_pool_size = pool
        try:
            depths = [await _depth(sessions)]
            passes: list[tuple[float, dict[str, int]]] = []
            for index in range(3):
                at = time.perf_counter()
                totals = await inbox_drain.drain_within(budget_seconds=PASS_SECONDS)
                passes.append((time.perf_counter() - at, totals))
                depths.append(await _depth(sessions))
                if index == 0:
                    # The fresh lane: the new delivery recorded in the first pass, the no-op settled unrecorded.
                    assert "indicator--fresh" in _stubbed["recorded"]
                    assert "indicator--noop" not in _stubbed["recorded"]
                    assert totals["recorded_noop"] >= 1
        finally:
            settings.ctem_signal_intake_db_pool_size = settings_pool

    settled = sum(t["recorded"] + t["recorded_noop"] + t["coalesced"] for _s, t in passes)
    seconds = sum(s for s, _t in passes)
    rate = settled / seconds
    per_delivery = sorted(_stubbed["record_seconds"])
    p50 = statistics.median(per_delivery)
    p95 = per_delivery[int(len(per_delivery) * 0.95) - 1]
    # The inbox's own cost per delivery a worker settles: the pass time each worker spends, less the stub's.
    workers = inbox.drain_workers()
    overhead = max(0.0, seconds * workers / max(settled, 1) - STUB_RECORD_SECONDS)
    claim_p50 = statistics.median(claims)
    claim_p95 = sorted(claims)[int(len(claims) * 0.95) - 1]
    print(  # noqa: T201 - the measured figures are pasted in the PR
        f"\n#4280 inbox perf: backlog {BACKLOG:,} rows (filled in {fill_seconds:.1f}s); claim of {inbox.DRAIN_BATCH}"
        f" at full depth p50 {claim_p50 * 1000:.1f} ms, p95 {claim_p95 * 1000:.1f} ms; {workers} workers,"
        f" {len(passes)} passes of {PASS_SECONDS:.0f} s: {settled:,} settled in {seconds:.1f}s = {rate:.0f}/s;"
        f" recording (stub {STUB_RECORD_SECONDS * 1000:.0f} ms) p50 {p50 * 1000:.1f} ms, p95 {p95 * 1000:.1f} ms;"
        f" inbox overhead {overhead * 1000:.1f} ms per delivery; depth {depths}"
    )
    assert all(later < earlier for earlier, later in itertools.pairwise(depths)), depths
    assert claim_p95 < 2 * TARGET_P95_SECONDS
    assert p95 < 2 * TARGET_P95_SECONDS
    assert overhead < 2 * TARGET_P95_SECONDS
    assert rate > TARGET_RATE / 2


async def _fill_creates(sessions: async_sessionmaker[AsyncSession], rows: int, *, hours_ago: float) -> None:
    """*rows* OpenCTI relationship creates (the bulk kind of #4973), one millisecond apart back from *hours_ago*."""
    async with sessions() as db:
        await db.execute(
            text(
                """
                INSERT INTO ctem_signal_inbox (id, provider, integration_id, event_key, payload, verified,
                                               attempts, created_at)
                SELECT gen_random_uuid(), 'opencti', 'perf', 'create',
                       json_build_object('data', json_build_object('id', 'relationship--' || g)),
                       true, 0, now() - (:hours || ' hours')::interval - (g || ' milliseconds')::interval
                FROM generate_series(1, :rows) AS g
                """
            ),
            {"rows": rows, "hours": str(hours_ago)},
        )
        await db.commit()
        await db.execute(text("ANALYZE ctem_signal_inbox"))
        await db.commit()


async def test_openaev_deliveries_behind_a_bulk_of_opencti_creates_are_claimed_in_the_next_pass(
    _stubbed: dict[str, Any],
) -> None:
    """#4973 acceptance: 300k creates older and newer than them; the OpenAEV results record in the first pass."""
    bulk = min(BACKLOG, 300_000)
    async with _database() as sessions:
        await _fill_creates(sessions, bulk // 2, hours_ago=36)
        # OpenAEV results accepted after the start of the wave, older than the fresh window.
        async with sessions() as db:
            for event in ("simulation_finished", "finding_created", "atomic_test_finished"):
                db.add(
                    CtemSignalInbox(
                        provider="openaev",
                        integration_id="perf",
                        event_key=event,
                        payload={"data": {"id": f"openaev--{event}"}},
                        verified=True,
                        created_at=datetime.now(UTC) - timedelta(hours=10),
                    )
                )
            await db.commit()
        await _fill_creates(sessions, bulk - bulk // 2, hours_ago=1)

        # The claim at full depth still reads the indexes: p95 under the #4280 guard.
        claims: list[float] = []
        for _ in range(20):
            async with sessions() as db:
                at = time.perf_counter()
                rows = await inbox.claim(db, inbox.DRAIN_BATCH)
                claims.append(time.perf_counter() - at)
                providers = [row.provider for row in rows]
                await db.rollback()
            assert len(providers) == inbox.DRAIN_BATCH
            assert providers.count("openaev") == 3
        claim_p95 = sorted(claims)[int(len(claims) * 0.95) - 1]

        totals = await inbox_drain.drain_within(budget_seconds=PASS_SECONDS)
        print(  # noqa: T201 - the measured figures are pasted in the PR
            f"\n#4973 other lane: {bulk:,} OpenCTI creates; claim p95 {claim_p95 * 1000:.1f} ms; first pass {totals}"
        )
        for event in ("simulation_finished", "finding_created", "atomic_test_finished"):
            assert f"openaev--{event}" in _stubbed["recorded"]
        assert totals["dead_lettered"] == 0
        async with sessions() as db:
            left = (
                await db.execute(
                    select(func.count()).select_from(CtemSignalInbox).where(CtemSignalInbox.provider == "openaev")
                )
            ).scalar_one()
            assert left == 0
    assert claim_p95 < 2 * TARGET_P95_SECONDS


async def test_a_pod_killed_mid_batch_leaves_the_attempts_and_the_rows_claimable_after_the_lease() -> None:
    """#4280 acceptance: a claim spends no attempt; past the lease the rows are claimed again."""
    async with _database() as sessions:
        await _fill(sessions, 500)
        async with sessions() as db:
            claimed = {row.id for row in await inbox.claim(db, 100)}
            await db.commit()
        # The pod dies here: nothing settles. Another drain skips the leased rows...
        async with sessions() as db:
            others = {row.id for row in await inbox.claim(db, 500)}
            await db.rollback()
        assert claimed.isdisjoint(others)
        # ...and takes them once the lease has passed, their attempts untouched.
        later = datetime.now(UTC) + timedelta(seconds=inbox.CLAIM_LEASE_SECONDS + 1)
        async with sessions() as db:
            again = {row.id for row in await inbox.claim(db, 500, now=later)}
            await db.rollback()
        assert claimed <= again
        async with sessions() as db:
            attempts = (
                await db.execute(select(CtemSignalInbox.attempts).where(CtemSignalInbox.id.in_(list(claimed))))
            ).scalars()
            assert set(attempts) == {0}


async def test_a_delivery_past_the_cap_is_dead_lettered_and_replayable(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4280 acceptance: past the cap a delivery is kept out of the claim, then replayed back into it."""

    async def failing(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("recorder down")

    monkeypatch.setattr(inbox_drain, "record", failing)
    async with _database() as sessions:
        row_id = uuid.uuid4()
        async with sessions() as db:
            db.add(
                CtemSignalInbox(
                    id=row_id,
                    provider="openaev",
                    integration_id="perf",
                    event_key="update",
                    payload={},
                    verified=True,
                    attempts=inbox.MAX_ATTEMPTS - 1,
                )
            )
            await db.commit()
        counts = await inbox_drain.drain(10)
        assert counts["dead_lettered"] == 1
        async with sessions() as db:
            assert await inbox.claim(db, 10) == []
            await db.rollback()
            row = await db.get(CtemSignalInbox, row_id)
            assert row is not None and row.dead_lettered_at is not None and "recorder down" in (row.last_error or "")
        async with sessions() as db:
            await inbox.replay_dead_letters(db, [row_id])
            await db.commit()
        async with sessions() as db:
            replayed = [r.id for r in await inbox.claim(db, 10)]
            assert replayed == [row_id]
            await db.rollback()
