# SPDX-License-Identifier: Apache-2.0

"""#5703: the worker stops taking work above its memory soft limit and resumes below it, ramps its
claims after a start, records its restarts, and the upgrade repair runs once per window off the pool.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from app.services import worker_memory

MIB = 1 << 20


def _cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, limit: str | None, current: int) -> Path:
    if limit is not None:
        (tmp_path / "memory.max").write_text(limit, encoding="utf-8")
    (tmp_path / "memory.current").write_text(str(current), encoding="utf-8")
    monkeypatch.setattr(worker_memory, "CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(worker_memory, "_last_sample", (0.0, None))
    monkeypatch.setattr(worker_memory, "_paused", False)
    monkeypatch.setattr(worker_memory, "SAMPLE_SECONDS", 0.0)
    return tmp_path


def _use(root: Path, current: int) -> None:
    (root / "memory.current").write_text(str(current), encoding="utf-8")


def test_admission_stops_above_the_soft_limit_and_resumes_below_the_resume_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _cgroup(tmp_path, monkeypatch, limit=str(2048 * MIB), current=1000 * MIB)
    assert worker_memory.thresholds() == (2048 * MIB * 70 // 100, 2048 * MIB * 60 // 100)
    assert worker_memory.admits() is True

    _use(root, 1500 * MIB)  # 73 %: above 70 %
    assert worker_memory.admits() is False
    assert worker_memory.paused() is True

    _use(root, 1300 * MIB)  # 63 %: below 70 % but above 60 %, still paused (no flapping)
    assert worker_memory.admits() is False

    _use(root, 1100 * MIB)  # 54 %: below 60 %, claims resume
    assert worker_memory.admits() is True
    assert worker_memory.paused() is False


def test_reclaimable_page_cache_is_not_counted_against_the_thresholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _cgroup(tmp_path, monkeypatch, limit=str(2048 * MIB), current=1800 * MIB)
    (root / "memory.stat").write_text(
        f"anon {900 * MIB}\nfile {900 * MIB}\nactive_file {100 * MIB}\ninactive_file {800 * MIB}\n",
        encoding="utf-8",
    )
    assert worker_memory.used_bytes() == 1000 * MIB  # 88 % charged, 49 % working set
    assert worker_memory.admits() is True

    (root / "memory.stat").write_text(f"inactive_file {100 * MIB}\n", encoding="utf-8")
    assert worker_memory.admits() is False  # 83 % working set: paused


def test_cgroup_v1_working_set_subtracts_total_inactive_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    v1 = tmp_path / "memory"
    v1.mkdir()
    (v1 / "memory.limit_in_bytes").write_text(str(2048 * MIB), encoding="utf-8")
    (v1 / "memory.usage_in_bytes").write_text(str(1500 * MIB), encoding="utf-8")
    (v1 / "memory.stat").write_text(f"inactive_file {9 * MIB}\ntotal_inactive_file {600 * MIB}\n", encoding="utf-8")
    monkeypatch.setattr(worker_memory, "CGROUP_ROOT", tmp_path)
    assert worker_memory.used_bytes() == 900 * MIB


def test_without_a_memory_limit_admission_never_pauses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cgroup(tmp_path, monkeypatch, limit="max", current=50_000 * MIB)
    assert worker_memory.limit_bytes() is None
    assert worker_memory.admits() is True


def test_zero_disables_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    _cgroup(tmp_path, monkeypatch, limit=str(2048 * MIB), current=2000 * MIB)
    monkeypatch.setattr(settings, "worker_memory_soft_limit_percent", 0)
    assert worker_memory.admits() is True


def test_claims_ramp_after_a_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    clock = {"now": 1000.0}
    import time

    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(settings, "worker_claim_ramp_seconds", 120)
    monkeypatch.setattr(worker_memory, "_started_at", 1000.0)

    assert worker_memory.ramp_limit(20) == 1  # the start: one run at a time
    clock["now"] = 1060.0
    assert worker_memory.ramp_limit(20) == 10  # half the ramp: half the slots
    clock["now"] = 1120.0
    assert worker_memory.ramp_limit(20) == 20  # past the ramp: every slot
    assert worker_memory.ramp_limit(0) == 0

    monkeypatch.setattr(settings, "worker_claim_ramp_seconds", 0)
    clock["now"] = 1000.0
    assert worker_memory.ramp_limit(20) == 20


def test_the_reconciler_claims_through_admission_and_the_ramp() -> None:
    from app.services import orchestration_reconciler

    source = inspect.getsource(orchestration_reconciler._run_cycle)
    assert "worker_memory.ramp_limit(available) if worker_memory.admits() else 0" in source


async def test_the_queue_takes_no_job_while_admission_is_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import queue as queue_mod

    cls: Any = queue_mod._teardown_safe_queue_cls()
    called: list[Any] = []

    async def _super_dequeue(self: Any, *args: Any, **kwargs: Any) -> str:
        called.append(args)
        return "job"

    base = cls.__mro__[1]
    monkeypatch.setattr(base, "dequeue", _super_dequeue)
    monkeypatch.setattr(queue_mod, "ADMISSION_PAUSE_SECONDS", 0.0)
    instance: Any = object.__new__(cls)

    monkeypatch.setattr(worker_memory, "admits", lambda: False)
    assert await cls.dequeue(instance, 0) is None
    assert called == []

    monkeypatch.setattr(worker_memory, "admits", lambda: True)
    assert await cls.dequeue(instance, 0) == "job"
    assert called == [(0,)]


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.zset: dict[str, float] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    async def zadd(self, key: str, mapping: dict[str, float]) -> None:
        self.zset.update(mapping)

    async def zremrangebyscore(self, key: str, low: float, high: float) -> None:
        self.zset = {m: s for m, s in self.zset.items() if not (low <= s <= high)}

    async def zrangebyscore(self, key: str, low: float, high: Any) -> list[str]:
        return [m for m, s in self.zset.items() if s >= low]


async def test_an_unclean_stop_is_counted_and_raises_the_restarts_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_mod
    from app.services.health import platform_checks

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_mod, "redis_client", _client)
    monkeypatch.setattr(worker_memory, "used_share", lambda: 0.95)
    monkeypatch.setenv("HOSTNAME", "worker-a")

    await worker_memory.note_start()  # the first start: clean
    assert await worker_memory.restarts_since(3600) == (1, 0, None)
    results = await platform_checks.worker_restarts(None, None)  # type: ignore[arg-type]
    assert results[0].check_id == "xtm_one.worker_restarts"
    assert not results[0].failing

    # The container is killed: no shutdown step, the running mark stays; the next start counts it.
    await worker_memory.note_start()
    starts, unclean, highest = await worker_memory.restarts_since(3600)  # type: ignore[misc]
    assert (starts, unclean, highest) == (2, 1, 0.95)
    results = await platform_checks.worker_restarts(None, None)  # type: ignore[arg-type]
    assert results[0].failing
    assert results[0].evidence["values"]["unclean_stops"] == 1

    # A clean stop clears the mark: the next start is clean.
    await worker_memory.note_clean_stop()
    await worker_memory.note_start()
    assert (await worker_memory.restarts_since(3600))[1] == 1  # type: ignore[index]


async def test_the_dispatch_lag_finding_fires_past_its_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import assignment_dispatch
    from app.services.health import platform_checks

    async def _stats(db: Any) -> dict[str, Any]:
        return {"oldest_age_seconds": 3600.0, "queued": 42, "assignments": {}}

    monkeypatch.setattr(assignment_dispatch, "read_dispatch_stats", _stats)
    results = await platform_checks.assignment_dispatch_lag(None, None)  # type: ignore[arg-type]
    assert results[0].check_id == "xtm_one.assignment_dispatch_lag"
    assert results[0].failing
    assert results[0].evidence["values"] == {"oldest_age_seconds": 3600, "queued": 42}

    async def _quiet(db: Any) -> dict[str, Any]:
        return {"oldest_age_seconds": 30.0, "queued": 1, "assignments": {}}

    monkeypatch.setattr(assignment_dispatch, "read_dispatch_stats", _quiet)
    results = await platform_checks.assignment_dispatch_lag(None, None)  # type: ignore[arg-type]
    assert not results[0].failing


def test_both_findings_are_registered() -> None:
    import app.services.health.platform_checks  # noqa: F401  (registers its checks)
    from app.services.health.engine import registered_checks

    ids = {check.check_id for check in registered_checks()}
    assert {"xtm_one.worker_restarts", "xtm_one.assignment_dispatch_lag"} <= ids


async def test_the_upgrade_repair_is_not_started_again_at_a_restart_once_attempted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_mod
    from app.services import ctem_family_key_repair as repair

    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    opened: list[bool] = []

    class _Session:
        async def __aenter__(self) -> Any:
            opened.append(True)
            raise RuntimeError("QueuePool limit reached, connection timed out")

        async def __aexit__(self, *exc: Any) -> None:
            return None

    import app.core.database as database

    monkeypatch.setattr(redis_mod, "redis_client", _client)
    monkeypatch.setattr(database, "maintenance_session", _Session)

    await repair.run_upgrade_repair()  # first start: attempted (and failed here)
    assert opened == [True]
    assert repair.UPGRADE_ATTEMPT_KEY in fake.values
    assert repair.UPGRADE_MARKER_KEY not in fake.values

    await repair.run_upgrade_repair()  # a restart in the window: not started again
    assert opened == [True]


def test_the_upgrade_repair_runs_outside_the_worker_pool() -> None:
    from app.services import ctem_family_key_repair as repair

    assert "maintenance_session as async_session" in inspect.getsource(repair.run_upgrade_repair)


def test_the_worker_preloads_the_opencrq_imports_at_start() -> None:
    from app import worker
    from app.services.inventory import opencrq_primary_assets

    opencrq_primary_assets.preload()  # imports cleanly, no cycle
    assert "preload_opencrq()" in inspect.getsource(worker.startup)


def test_the_worker_preloads_the_integration_tools_the_resume_teardown_imports() -> None:
    """cancel_partner_tasks imported integration_tools lazily at a restart and stalled the loop 3.8 s."""
    from app import worker
    from app.services import assignment_run_resume

    assert "from app.services.integration_tools import" in inspect.getsource(assignment_run_resume.cancel_partner_tasks)
    assert 'importlib.import_module("app.services.integration_tools")' in inspect.getsource(worker.startup)
