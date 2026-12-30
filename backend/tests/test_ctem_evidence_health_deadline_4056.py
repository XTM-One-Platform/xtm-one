# SPDX-License-Identifier: Apache-2.0

"""The evidence health pass honours its deadline and resumes from a cursor (#4056).

- With a deadline, the pass stops between two gaps, commits what it recorded (a batch counts
  every recorded gap, created or refreshed), keeps a cursor (scenario index, gap offset) and
  gives its cadence slot back, so the next cycle goes on from the cursor.
- The slot is kept only once a pass reaches its last scenario; a call within the cadence then
  does nothing.
- A cut pass keeps a partial outcome (``complete: false``, ``resumed``, the counts reached).
- A cancellation past the budget says the slot was given back (``SLOT_RELEASING_PASSES``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

import pytest

from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import evidence_health_pass, pass_budget
from app.services.ctem.signals import evidence_pass
from app.services.ctem.sources import evidence_health as health
from app.services.organization import profile as oc

SIZES = (112, 111, 111, 111, 111, 111, 111, 111, 111)  # 9 scenarios, 1,000 gaps


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        row = self.hashes.setdefault(key, {})
        row[field] = str(int(row.get(field, "0")) + amount)
        return int(row[field])

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zremrangebyscore(self, key: str, low: Any, high: float) -> int:
        row = self.zsets.get(key, {})
        gone = [member for member, score in row.items() if score <= high]
        for member in gone:
            del row[member]
        return len(gone)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        ranked = sorted(self.zsets.get(key, {}).items(), key=lambda item: item[1])
        stop = None if end == -1 else end + 1
        return ranked[start:stop]


class _Db:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _Reader:
    tenant, tenant_name = "t1", ""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def scenarios(self) -> list[dict[str, Any]]:
        return [{"id": f"s-{i}", "name": f"Scenario {i}"} for i in range(len(SIZES))]

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]:
        self.calls.append(scenario_id)
        index = int(scenario_id.split("-")[1])
        assets: list[dict[str, Any]] = [
            {
                "supportingAssetId": f"{scenario_id}-a{n}",
                "supportingAssetName": f"host-{scenario_id}-{n}",
                "markingRefs": [],
                "state": "never_measured",
                "lastEvidenceAt": None,
                "sources": [],
            }
            for n in range(SIZES[index])
        ]
        return {"assets": assets, "markingRefs": [], "sources": []}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The pass with a fake Redis, a patched recorder, and a clock that reads the gaps recorded."""
    from app.core import redis as redis_module
    from app.services import organizations
    from app.services.ctem.cases import (
        case_publish,
        coverage_cases,
        evidence_gap_signals,
        member_close,
        signal_admission,
        signal_record,
    )

    redis = FakeRedis()
    recorded: list[str] = []
    seen: set[str] = set()
    reader = _Reader()

    async def _client() -> FakeRedis:
        return redis

    async def _record(db: Any, **kw: Any) -> tuple[object, bool]:
        key = kw["signal"].dedupe_key
        created = key not in seen
        seen.add(key)
        recorded.append(key)
        return object(), created

    async def _evaluate(db: Any, row: Any, *, created: bool) -> None:
        return None

    async def _close_first_measured(db: Any, **kw: Any) -> int:
        return 0

    async def _publish(pending: Any) -> None:
        return None

    async def _primary(db: Any) -> Any:
        return type("Org", (), {"id": uuid.UUID(int=1)})()

    async def _version(db: Any, organization_id: Any) -> Any:
        return type("Row", (), {"profile": {"evidence_health": {"enabled": True, "integration": "i-1"}}})()

    async def _readers_for(db: Any, profile: Any) -> list[_Reader]:
        return [reader]

    async def _connected(db: Any) -> list[str]:
        return ["i-1"]

    monkeypatch.setattr(redis_module, "redis_client", _client)
    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _evaluate)
    monkeypatch.setattr(member_close, "close_first_measured", _close_first_measured)
    monkeypatch.setattr(coverage_cases, "settle_coverage_members", _close_first_measured)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(oc, "current_version", _version)
    monkeypatch.setattr(health, "readers_for", _readers_for)
    monkeypatch.setattr(evidence_pass, "connected_integration_ids", _connected)
    monkeypatch.setattr(evidence_gap_signals, "free_resolved", _close_first_measured)
    monkeypatch.setattr(evidence_gap_signals, "end_gaps", _close_first_measured)
    monkeypatch.setattr(evidence_gap_signals, "fold_copies", _close_first_measured)
    # The clock reads the gaps recorded: a deadline of 300 is past once 300 gaps were recorded.
    monkeypatch.setattr(health, "_clock", lambda: float(len(recorded)))
    return {"redis": redis, "recorded": recorded, "reader": reader}


async def test_a_cut_pass_commits_what_it_reached_and_the_next_one_resumes(world: dict[str, Any]) -> None:
    redis: FakeRedis = world["redis"]
    recorded: list[str] = world["recorded"]

    db = _Db()
    first = await evidence_health_pass.scheduled_pass(db, deadline=300.0)  # type: ignore[arg-type]
    assert first is not None
    assert first["complete"] is False and first["deferred"] is True and first["resumed"] == 0
    assert first["recorded"] == 300 and first["new"] == 300
    assert len(recorded) == 300
    # Every COMMIT_BATCH recorded gaps was committed, then the end of the cut pass.
    assert db.commits == 300 // health.COMMIT_BATCH + 1
    # The slot is given back and the cursor kept: scenario 2 (112 + 111 = 223 gaps before it), gap 77.
    assert health._CADENCE_SLOT_KEY not in redis.data
    cursor = json.loads(redis.data[health._CURSOR_KEY])["tenants"]["t1"]
    assert (cursor["scenario"], cursor["offset"]) == (2, 300 - 223)
    kept = json.loads(redis.data[health._LAST_KEY])
    assert kept["complete"] is False and kept["recorded"] == 300 and kept["by_state"] == {"never_measured": 300}

    second = await evidence_health_pass.scheduled_pass(_Db(), deadline=10_000.0)  # type: ignore[arg-type]
    assert second is not None and "deferred" not in second
    # Resumed at gap 301: nothing recorded twice, every gap recorded once.
    assert recorded[300] == "control_decay:opencrq:asset:s-2-a77:never_measured:open"
    assert len(recorded) == len(set(recorded)) == sum(SIZES)
    assert second["recorded"] == sum(SIZES) and second["new"] == sum(SIZES)
    assert health._CURSOR_KEY not in redis.data
    kept = json.loads(redis.data[health._LAST_KEY])
    assert kept["complete"] is True and kept["resumed"] == 1 and kept["scenarios"] == len(SIZES)
    # The slot is kept for the cadence: a third call within it does nothing.
    assert health._CADENCE_SLOT_KEY in redis.data
    calls = len(world["reader"].calls)
    assert await evidence_health_pass.scheduled_pass(_Db(), deadline=10_000.0) is None  # type: ignore[arg-type]
    assert len(world["reader"].calls) == calls and len(recorded) == sum(SIZES)


async def test_refreshed_gaps_reach_the_checkpoint(world: dict[str, Any]) -> None:
    """A pass over gaps already recorded (none new) still commits by batch (#4056 fix 2)."""
    await evidence_health_pass.scheduled_pass(_Db(), deadline=None)  # type: ignore[arg-type]
    await health.release_pass_slot()
    db = _Db()
    again = await evidence_health_pass.scheduled_pass(db)  # type: ignore[arg-type]
    assert again is not None and again["new"] == 0 and again["recorded"] == sum(SIZES)
    assert db.commits == sum(SIZES) // health.COMMIT_BATCH + 1


async def test_without_a_deadline_the_pass_ignores_a_kept_cursor(world: dict[str, Any]) -> None:
    """The purge resync and run_ctem_pass call the pass without a deadline: it reads every scenario."""
    await evidence_health_pass.scheduled_pass(_Db(), deadline=300.0)  # type: ignore[arg-type]
    world["recorded"].clear()
    whole = await evidence_health_pass.scheduled_pass(_Db())  # type: ignore[arg-type]
    assert whole is not None and whole["recorded"] == sum(SIZES)
    assert health._CURSOR_KEY not in world["redis"].data


async def test_a_cursor_for_other_inputs_is_dropped(world: dict[str, Any]) -> None:
    await evidence_health_pass.scheduled_pass(_Db(), deadline=300.0)  # type: ignore[arg-type]
    cursor = json.loads(world["redis"].data[health._CURSOR_KEY])
    cursor["tenants"]["t1"]["max_age_days"] += 1
    world["redis"].data[health._CURSOR_KEY] = json.dumps(cursor)
    world["recorded"].clear()
    result = await evidence_health_pass.scheduled_pass(_Db(), deadline=10_000.0)  # type: ignore[arg-type]
    assert result is not None and result["recorded"] == sum(SIZES) and result.get("resumed", 0) == 0


async def test_a_cancelled_pass_keeps_its_last_batch_cursor_and_gives_the_slot_back(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    """Cancelled past its budget mid-batch: the committed batches stay, the cursor names the last one."""
    from app.services.ctem.cases import signal_record

    recorded: list[str] = world["recorded"]
    original = signal_record.record_signal
    mid_batch = asyncio.Event()

    async def _stuck(db: Any, **kw: Any) -> tuple[object, bool]:
        if len(recorded) >= 60:
            mid_batch.set()
            await asyncio.Event().wait()
        return await original(db, **kw)

    monkeypatch.setattr(signal_record, "record_signal", _stuck)
    # Cancelled once the pass is known to be mid-batch, never after a wall-clock delay: a slow runner
    # could spend that delay before the first batch was committed.
    running = asyncio.ensure_future(evidence_health_pass.scheduled_pass(_Db(), deadline=10_000.0))  # type: ignore[arg-type]
    reached = asyncio.ensure_future(mid_batch.wait())
    await asyncio.wait({running, reached}, return_when=asyncio.FIRST_COMPLETED)
    reached.cancel()
    assert mid_batch.is_set(), "the pass ended before its second batch"
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    redis: FakeRedis = world["redis"]
    assert health._CADENCE_SLOT_KEY not in redis.data
    cursor = json.loads(redis.data[health._CURSOR_KEY])["tenants"]["t1"]
    assert (cursor["scenario"], cursor["offset"]) == (0, 50)


async def test_a_cancelled_evidence_health_pass_says_its_slot_was_given_back(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any], caplog: Any
) -> None:
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.01)

    async def stuck(_deadline: float) -> None:
        await asyncio.sleep(60)

    assert "evidence health" in passes.SLOT_RELEASING_PASSES
    with caplog.at_level(logging.WARNING, logger=passes.logger.name):
        await passes.run_pass("evidence health", stuck)
    line = next(r.getMessage() for r in caplog.records if "cancelled past its" in r.getMessage())
    assert "'evidence health'" in line and "slot was given back" in line
    cancelled = await passes.cancelled_passes(("evidence health",))
    assert cancelled["evidence health"]["slot"] == "released"
