# SPDX-License-Identifier: Apache-2.0
"""#3578: an inventory evaluation cut by its pass budget gives its daily slot back and resumes by cursor.

* a pass cancelled past its budget (``asyncio.CancelledError``) leaves the slot unset;
* with a deadline covering part of the inventory, the first cycle commits its batches and keeps a cursor,
  the next cycle resumes from it and completes; every finding is recorded exactly once and the kept
  outcome's ``evaluated`` is the total;
* a completed run keeps the 24 h slot and clears the cursor;
* without a deadline (the purge resync) the evaluation runs whole from the first record;
* a cursor kept under another threshold or other failed syncs is dropped: the run starts again.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import organizations
from app.services.ctem.cases import case_publish, device_lifecycle, signal_admission, signal_record
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.scheduling import inventory_staleness_pass
from app.services.ctem.signals import signal_sources as sources
from app.services.organization import profile as organization_context

ORG = uuid.uuid4()
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _records(n: int) -> list[Any]:
    # Every record is stale (30 days unseen, no sync): each one is a finding.
    ids = sorted(uuid.uuid4() for _ in range(n))
    return [
        SimpleNamespace(id=i, name=f"asset-{k}", source="openaev", sync_id="", last_seen_at=NOW - timedelta(days=30))
        for k, i in enumerate(ids)
    ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    redis = _Redis()
    records = _records(250)
    recorded: list[str] = []
    clock = SimpleNamespace(now=0.0)

    async def _client() -> _Redis:
        return redis

    async def _syncs(_db: Any) -> list[Any]:
        return []

    async def _page(_db: Any, _org: Any, after: uuid.UUID | None, size: int) -> list[Any]:
        rest = [r for r in records if after is None or r.id > after]
        return rest[:size]

    async def _count(_db: Any, _org: Any) -> int:
        return len(records)

    async def _record_signal(_db: Any, *, signal: Any, **_k: Any) -> Any:
        recorded.append(signal.dedupe_key)
        # Each record takes one tick of the fake clock.
        clock.now += 1.0
        return SimpleNamespace(), True

    async def _after(_db: Any, _signal: Any, *, created: bool) -> Any:
        return None

    async def _publish(_events: Any) -> int:
        return 0

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _profile(_db: Any, _org: Any) -> Any:
        return None, SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=14))

    from app.core import redis as redis_module

    monkeypatch.setattr(redis_module, "redis_client", _client)
    monkeypatch.setattr(staleness, "_read_syncs", _syncs)
    monkeypatch.setattr(staleness, "_read_page", _page)
    monkeypatch.setattr(staleness, "_count", _count)
    monkeypatch.setattr(device_lifecycle, "clock", lambda: clock.now)
    monkeypatch.setattr(staleness, "PAGE_SIZE", 120)
    monkeypatch.setattr(staleness, "BATCH_SIZE", 50)
    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _after)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    monkeypatch.setattr(sources, "parse_excluded", lambda _p: {})

    async def _no_edr(*_a: Any, **_k: Any) -> bool:
        return False

    # #3927 slice 4b: every source reads included here, so the EDR coverage step runs: no EDR record.
    from app.services.ctem.cases import sensor_coverage as ctem_sensor_coverage

    monkeypatch.setattr(ctem_sensor_coverage, "_edr_present", _no_edr)

    async def _no_code_repository_close(*_a: Any, **_k: Any) -> int:
        return 0

    # #4210: the close of observed code repositories runs after a completed evaluation; it reads cases
    # through the database, which this fake session does not carry (covered by test_code_repository_observed_4210).
    monkeypatch.setattr(staleness, "close_observed_code_repositories", _no_code_repository_close)

    async def _nothing_withdrawn(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"signals": 0, "cases": 0}

    # #7327: so does the withdrawal (covered by test_ctem_stale_source_looks_7327_postgres).
    monkeypatch.setattr(staleness, "withdraw_unlooked", _nothing_withdrawn)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(organization_context, "current_profile", _profile)
    return SimpleNamespace(redis=redis, records=records, recorded=recorded, clock=clock)


async def test_a_pass_cancelled_past_its_budget_gives_its_slot_back(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _cut(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise asyncio.CancelledError

    monkeypatch.setattr(staleness, "evaluate", _cut)
    with pytest.raises(asyncio.CancelledError):
        await inventory_staleness_pass.scheduled_pass(_Db(), deadline=world.clock.now + 10)  # type: ignore[arg-type]
    assert staleness._SLOT_KEY not in world.redis.store
    # The next cycle runs it again.
    assert await staleness.pass_due() is True


async def test_a_run_past_its_deadline_resumes_from_its_cursor_and_records_each_finding_once(
    world: SimpleNamespace,
) -> None:
    db = _Db()
    # One cycle covers about half of the inventory (each record costs one tick).
    first = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 120)  # type: ignore[arg-type]
    assert first is not None and first["complete"] is False and first["deferred"] is True
    assert 0 < first["evaluated"] < len(world.records)
    assert db.commits >= 2  # committed batch by batch, not once at the end
    assert staleness._SLOT_KEY not in world.redis.store
    cursor = json.loads(world.redis.store[staleness._CURSOR_KEY])
    assert cursor["counts"]["evaluated"] == first["evaluated"]
    assert staleness._LAST_KEY not in world.redis.store

    second = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 1000)  # type: ignore[arg-type]
    assert second is not None and second["complete"] is True and second["resumed"] == 1
    assert second["evaluated"] == len(world.records) == second["unseen"]
    assert second["at"] == first["at"]
    assert sorted(world.recorded) == sorted(f"stale_asset:xtm_one:unseen:{r.id}" for r in world.records)
    assert len(set(world.recorded)) == len(world.recorded)
    kept = json.loads(world.redis.store[staleness._LAST_KEY])
    assert kept["evaluated"] == len(world.records) and kept["truncated"] == 0
    assert staleness._CURSOR_KEY not in world.redis.store


async def test_a_completed_run_keeps_its_daily_slot(world: SimpleNamespace) -> None:
    db = _Db()
    done = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 10_000)  # type: ignore[arg-type]
    assert done is not None and done["complete"] is True and done["evaluated"] == len(world.records)
    assert world.redis.store[staleness._SLOT_KEY] == "1"
    assert await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 10_000) is None  # type: ignore[arg-type]


async def test_the_purge_resync_evaluates_whole_from_the_first_record(world: SimpleNamespace) -> None:
    # A cursor left by a cut run is not read without a deadline: the resync starts again from the start.
    world.redis.store[staleness._CURSOR_KEY] = json.dumps(
        {
            "organization_id": str(ORG),
            "at": NOW.isoformat(),
            "after": str(world.records[100].id),
            "counts": {"evaluated": 101},
            "recorded": 101,
        }
    )
    await staleness.release_pass_slot()
    out = await inventory_staleness_pass.scheduled_pass(_Db())  # type: ignore[arg-type]
    assert out is not None and out["complete"] is True and out["evaluated"] == len(world.records)
    assert len(world.recorded) == len(world.records)
    assert staleness._CURSOR_KEY not in world.redis.store


async def test_a_cursor_kept_under_another_threshold_restarts_from_the_first_record(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _Db()
    first = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 120)  # type: ignore[arg-type]
    assert first is not None and first["complete"] is False
    cursor = json.loads(world.redis.store[staleness._CURSOR_KEY])
    assert cursor["inputs"] == {"stale_after_days": 14, "sync_ids": [], "failed_syncs": []}

    async def _profile(_db: Any, _org: Any) -> Any:
        return None, SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=7))

    monkeypatch.setattr(organization_context, "current_profile", _profile)
    second = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 1000)  # type: ignore[arg-type]
    # The threshold changed since the cut: the run does not mix inputs, it evaluates whole again.
    assert second is not None and second["complete"] is True and second["resumed"] == 0
    assert second["stale_after_days"] == 7
    assert second["evaluated"] == len(world.records) == second["unseen"]
    assert staleness._CURSOR_KEY not in world.redis.store


async def test_a_cursor_kept_before_a_sync_was_deleted_restarts_from_the_first_record(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    healthy = SimpleNamespace(
        id=uuid.uuid4(),
        enabled=True,
        frequency="daily",
        paused_reason="",
        last_run_at=datetime.now(UTC),
        last_result={},
    )

    async def _one_sync(_db: Any) -> list[Any]:
        return [healthy]

    monkeypatch.setattr(staleness, "_read_syncs", _one_sync)
    db = _Db()
    first = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 120)  # type: ignore[arg-type]
    assert first is not None and first["complete"] is False
    cursor = json.loads(world.redis.store[staleness._CURSOR_KEY])
    assert cursor["inputs"]["sync_ids"] == [str(healthy.id)] and cursor["inputs"]["failed_syncs"] == []

    async def _no_sync(_db: Any) -> list[Any]:
        return []

    # The healthy sync was deleted with its rows left: the failed syncs are unchanged, the syncs are not.
    monkeypatch.setattr(staleness, "_read_syncs", _no_sync)
    second = await inventory_staleness_pass.scheduled_pass(db, deadline=world.clock.now + 1000)  # type: ignore[arg-type]
    assert second is not None and second["complete"] is True and second["resumed"] == 0
    assert second["evaluated"] == len(world.records)
    assert staleness._CURSOR_KEY not in world.redis.store


def test_a_cursor_of_another_organization_is_ignored() -> None:
    cursor = {"organization_id": str(uuid.uuid4()), "at": NOW.isoformat(), "after": str(uuid.uuid4()), "counts": {}}
    assert staleness._resumed_from(cursor, ORG) is None
    assert staleness._resumed_from({"organization_id": str(ORG), "at": "nope"}, ORG) is None
