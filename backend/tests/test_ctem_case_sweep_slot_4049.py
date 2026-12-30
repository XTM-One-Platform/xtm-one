# SPDX-License-Identifier: Apache-2.0

"""A case sweep cancelled past its budget keeps no hourly slot and never skips the catch-up (#4049).

- ``catch_up`` runs first in ``_case_sweep``, so a sweep that spends the budget never starves it.
  #6628: the profile recheck is a pass of its own and never runs in the sweep.
- A cancelled (or failing) case sweep gives its slot ``ctem:cases:sweep`` back: the next
  cycle runs it again; a completed sweep holds the slot for one cadence (no extra sweep).
- The cancellation is observable: the log line says what it left, the pass is counted for
  the hour and ``get_fleet_health`` answers it as ``ctem_pass_cancelled``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from app.services import fleet_health_signals as signals
from app.services.ctem.cases import case_publish
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import case_sweep, pass_budget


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


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def commit(self) -> None:
        return None


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    from app.core import redis as redis_module

    client = FakeRedis()

    async def _client() -> FakeRedis:
        return client

    monkeypatch.setattr(redis_module, "redis_client", _client)
    return client


@pytest.fixture
def sweep_world(monkeypatch: pytest.MonkeyPatch, redis: FakeRedis) -> dict[str, Any]:
    """The case sweep's collaborators, recorded; ``world['sweep_sleep']`` makes the sweep run long."""
    import app.core.database as database
    from app.services import coordination_retention
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.cases import cases_store as ctem_cases_store
    from app.services.ctem.cases import decision_due
    from app.services.ctem.decisions import decision_groups as ctem_decision_groups
    from app.services.ctem.scoping import parked_recheck
    from app.services.ctem.validation import retest_launches as ctem_retest_launches

    world: dict[str, Any] = {"calls": [], "sweep_sleep": 0.0}

    async def paused() -> bool:
        return False

    async def retention() -> dict[str, int]:
        return {"ctem_signal_unmatched_days": 0}

    async def catch_up(**_kw: Any) -> int:
        world["calls"].append("catch_up")
        return 3

    async def recheck_parked(_db: Any, **_kw: Any) -> dict[str, int]:
        world["calls"].append("recheck_parked")
        return {}

    async def sweep(_db: Any, **kw: Any) -> dict[str, int]:
        world["calls"].append("sweep")
        kw["progress"].update(step="owners", steps_done=1)
        await asyncio.sleep(world["sweep_sleep"])
        return {}

    async def publish_pending(_pending: Any) -> int:
        return 0

    async def zero(_db: Any) -> int:
        return 0

    monkeypatch.setattr(passes, "_paused", paused)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(coordination_retention, "effective_coordination_retention", retention)
    monkeypatch.setattr(ctem_case_routing, "catch_up", catch_up)
    monkeypatch.setattr(parked_recheck, "recheck_parked", recheck_parked)
    monkeypatch.setattr(case_sweep, "sweep", sweep)
    monkeypatch.setattr(case_publish, "publish_pending", publish_pending)
    monkeypatch.setattr(ctem_cases_store, "cancel_orphaned_close_work", zero)
    monkeypatch.setattr(ctem_cases_store, "answer_orphaned_evidence_requests", zero)
    monkeypatch.setattr(ctem_decision_groups, "consolidate", zero)
    monkeypatch.setattr(decision_due, "follow_open", zero)
    monkeypatch.setattr(ctem_decision_groups, "prune_open_groups", zero)
    monkeypatch.setattr(ctem_retest_launches, "fold_open_launches", zero)
    return world


async def test_a_cancelled_sweep_has_caught_up_and_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis, sweep_world: dict[str, Any], caplog: Any
) -> None:
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.05)
    sweep_world["sweep_sleep"] = 60.0
    with caplog.at_level(logging.WARNING, logger=passes.logger.name):
        await passes.run_pass("case sweep", passes._case_sweep)
    # The catch-up ran before the sweep that spent the budget.
    assert sweep_world["calls"] == ["catch_up", "sweep"]
    # The slot is free: the next cycle (within LOOP_SECONDS) runs the sweep again.
    assert case_sweep.SWEEP_SLOT_KEY not in redis.data
    sweep_world["sweep_sleep"] = 0.0
    sweep_world["calls"].clear()
    await passes.run_pass("case sweep", passes._case_sweep)
    assert sweep_world["calls"] == ["catch_up", "sweep"]
    line = next(r.getMessage() for r in caplog.records if "cancelled past its" in r.getMessage())
    assert "'case sweep'" in line and "slot was given back" in line
    assert "the rest waits for the next cycle" not in line


async def test_a_completed_sweep_holds_the_slot_for_one_cadence(redis: FakeRedis, sweep_world: dict[str, Any]) -> None:
    await passes.run_pass("case sweep", passes._case_sweep)
    assert sweep_world["calls"] == ["catch_up", "sweep"]
    assert case_sweep.SWEEP_SLOT_KEY in redis.data
    sweep_world["calls"].clear()
    await passes.run_pass("case sweep", passes._case_sweep)
    assert sweep_world["calls"] == []


async def test_a_failing_sweep_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis, sweep_world: dict[str, Any]
) -> None:
    async def broken(_db: Any, **_kw: Any) -> dict[str, int]:
        raise RuntimeError("database gone")

    monkeypatch.setattr(case_sweep, "sweep", broken)
    await passes.run_pass("case sweep", passes._case_sweep)
    assert case_sweep.SWEEP_SLOT_KEY not in redis.data


async def test_another_cancelled_pass_says_it_waits_for_its_next_due_run(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis, caplog: Any
) -> None:
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.01)

    async def stuck(_deadline: float) -> None:
        await asyncio.sleep(60)

    with caplog.at_level(logging.WARNING, logger=passes.logger.name):
        await passes.run_pass("cases recompute", stuck)
    line = next(r.getMessage() for r in caplog.records if "cancelled past its" in r.getMessage())
    assert "'cases recompute'" in line and "next due run" in line
    assert await passes.cancelled_passes(("cases recompute",)) == {
        "cases recompute": {
            "count": 1,
            "last_at": str(int(max(redis.zsets["ctem:pass-cancelled-at:cases recompute"].values()))),
            "slot": "kept",
        }
    }


async def test_the_fleet_health_finding_names_the_cancelled_pass(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis
) -> None:
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.01)

    async def stuck(_deadline: float) -> None:
        await asyncio.sleep(60)

    for _ in range(2):
        await passes.run_pass("case sweep", stuck)
    [finding] = await signals._cancelled_pass_findings()
    assert finding.kind == "ctem_pass_cancelled"
    assert finding.evidence == ["case_sweep:2"]
    assert "'case sweep' x2, last at " in finding.summary and "slot was given back" in finding.summary
    assert signals.FINDING_FIX["ctem_pass_cancelled"] == signals.FIX_OWNER


async def test_no_cancellation_no_finding(redis: FakeRedis) -> None:
    assert await signals._cancelled_pass_findings() == []


def test_only_a_case_automation_hears_the_cancelled_pass() -> None:
    assert signals._hears_case_events("platform_event", {"event": "ctem_case.opened"})
    assert signals._hears_case_events("platform_event", {"event": ["work_item.note_added", "ctem_case.stalled"]})
    assert not signals._hears_case_events("platform_event", {"event": "work_item.note_added"})
    assert not signals._hears_case_events("schedule", {"cron": "0 * * * *"})
