# SPDX-License-Identifier: Apache-2.0

"""#5738 slice 2: memory is seen, never blocking, and the runs whose trigger was lost are listed with a re-run.

* a worker whose working set stays at or above 80 % of its limit for 10 minutes raises
  ``xtm_one.worker_memory_high`` (a warning: nothing stops claiming on it);
* a run that never started before its queue bound, or lost to restarts and never resumed, and never
  queued again, is listed by ``xtm_one.runs_lost_unstarted`` with its assignment, trigger kind,
  correlation key and trigger payload;
* an administrator re-runs one once with its payload; nothing is replayed automatically.
"""

from __future__ import annotations

import inspect
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import assignment_engine as ae
from app.services import lost_runs, worker_memory

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def hget(self, key: str, field: str) -> Any:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hashes.setdefault(key, {})[field] = value

    async def hdel(self, key: str, field: str) -> None:
        self.hashes.get(key, {}).pop(field, None)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_mod

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_mod, "redis_client", _client)
    monkeypatch.setenv("HOSTNAME", "worker-a")
    return fake


# -- memory seen, never blocking -------------------------------------------------------------------


async def test_high_memory_is_reported_after_ten_minutes_and_cleared_below_the_line(
    fake_redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from app.services.health import platform_checks

    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    share = {"value": 0.92}
    monkeypatch.setattr(worker_memory, "used_share", lambda: share["value"])

    await worker_memory.note_running()
    results = await platform_checks.worker_memory_high(None, NOW)  # type: ignore[arg-type]
    assert results[0].check_id == "xtm_one.worker_memory_high"
    assert not results[0].failing  # high, but not for 10 minutes yet

    for _ in range(21):  # the running mark is refreshed every 30 s
        clock["now"] += 30
        await worker_memory.note_running()
    results = await platform_checks.worker_memory_high(None, NOW)  # type: ignore[arg-type]
    assert results[0].failing
    assert results[0].severity == "warning"
    assert results[0].evidence["values"]["memory_percent"] == 92
    assert results[0].evidence["threshold"] == platform_checks.WORKER_MEMORY_HIGH_SECONDS
    assert results[0].evidence["values"]["high_for_seconds"] >= 600

    share["value"] = 0.50
    await worker_memory.note_running()
    results = await platform_checks.worker_memory_high(None, NOW)  # type: ignore[arg-type]
    assert not results[0].failing


async def test_a_stale_high_memory_mark_of_a_gone_worker_is_not_read(
    fake_redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    now = 2_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    fake_redis.hashes[worker_memory.MEMORY_HIGH_KEY] = {"gone": f"{now - 7200:.3f}|{now - 3600:.3f}|0.95"}
    assert await worker_memory.memory_high_workers() == []


async def test_a_clean_stop_clears_the_high_memory_mark(fake_redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_memory, "used_share", lambda: 0.9)
    await worker_memory.note_running()
    assert "worker-a" in fake_redis.hashes[worker_memory.MEMORY_HIGH_KEY]
    await worker_memory.note_clean_stop()
    assert "worker-a" not in fake_redis.hashes[worker_memory.MEMORY_HIGH_KEY]


def test_neither_memory_nor_lost_runs_ever_touch_the_claim_path() -> None:
    from app.services import orchestration_reconciler

    source = inspect.getsource(orchestration_reconciler)
    for name in ("memory_high_workers", "MEMORY_HIGH", "lost_runs", "rerun_lost_run"):
        assert name not in source


# -- the lost runs ------------------------------------------------------------------------------------


def _run(context: dict[str, Any], *, stop_reason: str | None = ae.EXPIRED_NOT_STARTED_STOP_REASON, **kw: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=kw.get("assignment_id", uuid.uuid4()),
        trigger_context=context,
        trigger_payload=kw.get("trigger_payload", {}),
        stop_reason=stop_reason,
        completed_at=kw.get("completed_at", NOW - timedelta(minutes=30)),
    )


@pytest.mark.parametrize(
    ("context", "stop_reason", "expected"),
    [
        pytest.param({"type": "platform_event"}, ae.EXPIRED_NOT_STARTED_STOP_REASON, True, id="expired-event-run"),
        pytest.param({"type": "schedule"}, ae.EXPIRED_NOT_STARTED_STOP_REASON, True, id="expired-schedule-fire"),
        pytest.param(
            {"type": "integration_event", ae.REQUEUED_AFTER_EXPIRY_KEY: "r0"},
            ae.EXPIRED_NOT_STARTED_STOP_REASON,
            True,
            id="expired-4347-replay",
        ),
        pytest.param({"type": "webhook", "lost_to_restarts": {"resumes": 3}}, None, True, id="lost-to-restarts"),
        pytest.param(
            {"type": "webhook", "requeued_as": "r2"}, ae.EXPIRED_NOT_STARTED_STOP_REASON, False, id="already-re-run"
        ),
        pytest.param({"type": "platform_event"}, "completed", False, id="a-run-that-ran"),
    ],
)
def test_which_runs_are_lost(context: dict[str, Any], stop_reason: str | None, expected: bool) -> None:
    assert ae.is_lost_run(_run(context, stop_reason=stop_reason)) is expected


class _Db:
    def __init__(self, runs: list[Any], names: dict[Any, str] | None = None) -> None:
        self._runs = runs
        self._names = names or {}
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *_a: Any, **_k: Any) -> Any:
        self.statements.append(statement)
        runs = self._runs
        names = list(self._names.items())
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: runs), all=lambda: names)

    async def get(self, _model: Any, key: Any) -> Any:
        return next((r for r in self._runs if r.id == key), None)


async def test_a_lost_run_is_listed_with_its_assignment_trigger_key_and_payload() -> None:
    assignment = uuid.uuid4()
    payload = {"correlation_key": "deck-bootstrap:board-q1", "event": "timer.due"}
    lost = _run({"type": "platform_event", "event": "timer.due"}, assignment_id=assignment, trigger_payload=payload)
    re_run = _run({"type": "webhook", "requeued_as": "r3"})
    rows = await lost_runs.lost_runs(_Db([lost, re_run], {assignment: "Deck bootstrap"}), now=NOW)
    assert rows == [
        {
            "run_id": str(lost.id),
            "assignment_id": str(assignment),
            "assignment_name": "Deck bootstrap",
            "trigger": "platform_event",
            "reference": "deck-bootstrap:board-q1",
            "cause": "expired_not_started",
            "ended_at": lost.completed_at.isoformat(),
            "trigger_payload": payload,
        }
    ]


async def test_requeued_runs_are_left_out_before_the_read_limit() -> None:
    """A re-queued run never takes a slot of the READ_LIMIT window (review on #5825)."""
    from sqlalchemy.dialects import postgresql

    db = _Db([])
    await lost_runs.lost_runs(db, now=NOW)
    pg = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = db.statements[0].compile(dialect=pg)
    where, _, tail = str(compiled).partition("ORDER BY")
    key_param = next(name for name, value in compiled.params.items() if value == lost_runs.REQUEUED_AS_KEY)
    # SQLAlchemy 2.1 renders the bound key as ``%(name)s::TEXT``; 2.0 had no cast.
    assert re.search(rf"{key_param}\)s(::\w+)?\) IS NULL", where) or f"{key_param}) IS NULL" in where
    assert "LIMIT" in tail


async def test_a_large_payload_is_cut_in_the_listing() -> None:
    lost = _run({"type": "webhook"}, trigger_payload={"body": "x" * 5000})
    (row,) = await lost_runs.lost_runs(_Db([lost]), now=NOW)
    assert isinstance(row["trigger_payload"], str) and len(row["trigger_payload"]) == lost_runs.PAYLOAD_CHARS


async def test_the_rerun_replays_a_lost_run_once_and_refuses_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    lost = _run({"type": "platform_event"})
    ran = _run({"type": "platform_event"}, stop_reason="completed")
    calls: list[Any] = []

    async def _rerun(_db: Any, run: Any) -> str | None:
        calls.append(run)
        return "fresh" if ae.is_lost_run(run) else None

    monkeypatch.setattr(ae, "rerun_lost_run", _rerun)
    db = _Db([lost, ran])
    assert await lost_runs.rerun(db, str(lost.id)) == "fresh"
    assert await lost_runs.rerun(db, str(ran.id)) is None
    assert await lost_runs.rerun(db, "not-a-uuid") is None
    assert await lost_runs.rerun(db, str(uuid.uuid4())) is None
    assert calls == [lost, ran]


async def test_the_lost_runs_finding_names_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.health import platform_checks

    async def _lost(_db: Any, *, now: Any = None) -> list[dict[str, Any]]:
        return [{"run_id": "r", "trigger": "webhook", "assignment_id": "a", "reference": "evt-1"}]

    monkeypatch.setattr(lost_runs, "lost_runs", _lost)
    results = await platform_checks.runs_lost_unstarted(None, NOW)  # type: ignore[arg-type]
    assert results[0].check_id == "xtm_one.runs_lost_unstarted"
    assert results[0].failing
    assert results[0].evidence["values"] == {"runs": 1}
    assert results[0].evidence["runs"][0]["reference"] == "evt-1"

    async def _none(_db: Any, *, now: Any = None) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(lost_runs, "lost_runs", _none)
    assert not (await platform_checks.runs_lost_unstarted(None, NOW))[0].failing  # type: ignore[arg-type]


def test_the_rerun_route_is_for_administrators_only() -> None:
    from app.api.v1 import platform_health_findings

    source = inspect.getsource(platform_health_findings.rerun_lost_run)
    assert "if not user.is_admin" in source and "HTTP_403_FORBIDDEN" in source
    assert "log_audit" in source


def test_both_findings_are_registered() -> None:
    import app.services.health.platform_checks  # noqa: F401  (registers its checks)
    from app.services.health.engine import registered_checks

    ids = {check.check_id for check in registered_checks()}
    assert {"xtm_one.worker_memory_high", "xtm_one.runs_lost_unstarted"} <= ids
