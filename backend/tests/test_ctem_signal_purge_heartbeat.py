# SPDX-License-Identifier: Apache-2.0

"""#2652: a purge resync longer than the pause TTL keeps its job lock and intake pause; a dead job loses both.

#3129: a dead job is read interrupted within the liveness TTL (90 s), not the lock's 2 h.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import intake_pause
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge

ADMIN = uuid.UUID("00000000-0000-4000-8000-000000000001")
#: One test second in real seconds: a 180 s resync runs 1.8 s, a 60 s TTL 0.6 s.
SCALE = 0.01


class _ExpiringRedis:
    """A Redis with key expiry on a scaled clock: set (nx, ex), get, exists, delete."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[str, float | None]] = {}

    def _live(self, key: str) -> bool:
        item = self.data.get(key)
        if item is None:
            return False
        if item[1] is not None and time.monotonic() >= item[1]:
            del self.data[key]
            return False
        return True

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and self._live(key):
            return False
        self.data[key] = (value, None if ex is None else time.monotonic() + ex * SCALE)
        return True

    async def get(self, key: str) -> str | None:
        return self.data[key][0] if self._live(key) else None

    async def exists(self, key: str) -> int:
        return int(self._live(key))

    async def ttl(self, key: str) -> int:
        if not self._live(key):
            return -2
        expires = self.data[key][1]
        return -1 if expires is None else round((expires - time.monotonic()) / SCALE)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _ExpiringRedis:
    fake = _ExpiringRedis()

    async def _client() -> _ExpiringRedis:
        return fake

    async def _scaled_sleep(seconds: float) -> None:
        await asyncio.sleep(seconds * SCALE)

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setattr(purge, "_sleep", _scaled_sleep)
    monkeypatch.setattr(purge, "PAUSE_TTL_SECONDS", 60)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    return fake


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def _patch_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _cases(sessions: Any, actor_id: Any, *, progress: Any, **_kw: Any) -> int:
        return 0

    async def _signals(sessions: Any, *, progress: Any) -> int:
        return 0

    async def _raised(db: Any) -> dict[str, int]:
        return {}

    async def _reraise(sessions: Any) -> dict[str, Any]:
        return {"recorded": 0}

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

    monkeypatch.setattr(purge, "purge_cases", _cases)
    monkeypatch.setattr(purge, "purge_signals", _signals)
    monkeypatch.setattr(purge, "clear_raised_state", _raised)
    monkeypatch.setattr(purge, "_audit", _noop)
    monkeypatch.setattr(purge, "_announce", _noop)
    monkeypatch.setattr(purge, "_hold_recompute", _noop)
    monkeypatch.setattr(ctem_signal_resync, "reraise_held", _reraise)

    async def _snapshot(sessions: Any) -> dict[str, int]:
        return {"kept": 0, "not_kept": 0}

    async def _replay(sessions: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(purge, "snapshot_manual", _snapshot)

    async def _no_hand_made_cases(_sessions: Any) -> dict[str, Any]:
        return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}

    monkeypatch.setattr(purge, "keep_manual_cases", _no_hand_made_cases)
    monkeypatch.setattr(purge, "_replay_manual", _replay)


@pytest.mark.asyncio
async def test_a_resync_three_ttls_long_stays_running_paused_and_alone(
    redis: _ExpiringRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_steps(monkeypatch)
    seen: list[tuple[str | None, bool, bool, bool]] = []

    async def _slow_source(**kw: Any) -> dict[str, Any]:
        # 180 test seconds, three TTLs: the state is read every 10 test seconds, as another pod would.
        for _ in range(18):
            await asyncio.sleep(10 * SCALE)
            await kw["on_read"]()
            status = await purge.read_status()
            seen.append(
                (
                    status and status["state"],
                    bool(await redis.exists(intake_pause.PAUSE_KEY)),  # what every other pod reads
                    await purge._take_job(),  # a second purge
                    bool(await redis.exists(intake_pause.JOB_LOCK_KEY)),
                )
            )
        await kw["progress"]("vulnerability", 18)
        return {"routes": {}}

    assert await purge._take_job() is True
    status = purge.new_status("long", SimpleNamespace(id=ADMIN), resync=True)
    done = await purge.run_job(status, ADMIN, sessions=_Session, resync=_slow_source)

    assert len(seen) == 18
    assert all(state == "running" for state, _, _, _ in seen)
    # #2820: intake reopens on every pod once the delete step ends; the job lock keeps the job alone.
    assert not any(paused for _, paused, _, _ in seen), "intake still paused mid-resync"
    assert not any(second for _, _, second, _ in seen), "a second purge started mid-resync"
    assert all(lock for _, _, _, lock in seen)
    assert done["state"] == "done" and done["error"] is None
    progress = done["steps"]["resync"]["counts"]["progress"]
    assert progress["read"] == 18 and progress["routes_done"] == 1
    # Resumed and released at the end: intake runs again, the next purge may start.
    assert not await redis.exists(intake_pause.PAUSE_KEY) and not await redis.exists(intake_pause.JOB_LOCK_KEY)


@pytest.mark.asyncio
async def test_a_job_whose_process_died_reads_interrupted_within_one_ttl(redis: _ExpiringRedis) -> None:
    """No heartbeat runs (the process is gone): the lock and the pause end with their TTL."""
    assert await purge._take_job() is True
    await purge.pause_intake()
    status = purge.new_status("dead", SimpleNamespace(id=ADMIN), resync=True)
    status["step"] = "resync"
    status["steps"]["resync"]["state"] = "running"
    await purge._write_status(status)
    intake_pause.LOCAL["paused"] = False  # another pod's view: only Redis says intake is paused

    assert (await purge.read_status())["state"] == "running"  # type: ignore[index]
    await asyncio.sleep(61 * SCALE)

    read = await purge.read_status()
    assert read is not None and read["state"] == "failed" and read["interrupted"] is True
    assert read["intake_paused"] is False
    assert await purge._take_job() is True


@pytest.mark.asyncio
async def test_the_heartbeat_stops_with_the_job(redis: _ExpiringRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_steps(monkeypatch)
    assert await purge._take_job() is True
    status = purge.new_status("short", SimpleNamespace(id=ADMIN), resync=False)
    await purge.run_job(status, ADMIN, sessions=_Session)
    await asyncio.sleep(25 * SCALE)  # past one heartbeat interval: nothing writes the keys back
    assert not await redis.exists(intake_pause.JOB_LOCK_KEY) and not await redis.exists(intake_pause.PAUSE_KEY)
    assert not [t for t in asyncio.all_tasks() if (t.get_name() or "").startswith("ctem-signal-purge-heartbeat")]


def _resync_cut_on_another_pod() -> dict[str, Any]:
    status = purge.new_status("cut", SimpleNamespace(id=ADMIN), resync=True)
    status["step"] = "resync"
    for step in ("pause", "purge"):
        status["steps"][step]["state"] = "done"
    status["steps"]["resync"] = {"state": "running", "counts": {"paths": {"vulnerability": 231}}}
    return status


@pytest.mark.asyncio
async def test_a_job_whose_pod_died_reads_interrupted_and_resumable_within_the_liveness_ttl(
    redis: _ExpiringRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3129: the dead pod's lock and pause last 2 h; its liveness key 90 s, and the status reads it."""
    monkeypatch.setattr(purge, "PAUSE_TTL_SECONDS", 7200)
    dead = "pod-a:7:deadbeef"
    await redis.set(intake_pause.JOB_LOCK_KEY, dead, ex=7200)
    await redis.set(intake_pause.PAUSE_KEY, dead, ex=7200)
    await redis.set(intake_pause.ALIVE_KEY, dead, ex=intake_pause.ALIVE_TTL_SECONDS)
    await purge._write_status(_resync_cut_on_another_pod())
    intake_pause.LOCAL["status"] = None  # this pod never ran it

    assert (await purge.read_status())["state"] == "running"  # type: ignore[index]
    assert await purge._take_job() is False and await intake_pause.job_running()

    await asyncio.sleep((intake_pause.ALIVE_TTL_SECONDS + 1) * SCALE)  # the pod restarted: nothing refreshes
    assert await redis.exists(intake_pause.JOB_LOCK_KEY)  # the 2 h lock is still there
    read = await purge.read_status()
    assert read is not None and read["state"] == "failed" and read["interrupted"] is True
    assert read["error"] == purge.INTERRUPTED_ERROR and read["intake_paused"] is False
    assert not await intake_pause.intake_paused() and not await intake_pause.job_running()
    view = purge.resume_view(read)
    assert view["resumable"] is True and "vulnerability" not in view["routes"] and view["routes"]

    # The resume takes the dead job's lock over; a second taker is kept out.
    assert await purge._take_job() is True
    assert await redis.get(intake_pause.JOB_LOCK_KEY) == intake_pause.OWNER
    assert await purge._take_job() is False


@pytest.mark.asyncio
async def test_a_resync_longer_than_the_liveness_ttl_on_a_live_pod_never_reads_interrupted(
    redis: _ExpiringRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3129 keeps #2652: the heartbeat refreshes the liveness key well inside its TTL."""
    monkeypatch.setattr(purge, "PAUSE_TTL_SECONDS", 7200)
    _patch_steps(monkeypatch)
    seen: list[tuple[str | None, bool]] = []

    async def _slow_source(**kw: Any) -> dict[str, Any]:
        # 300 test seconds, more than three liveness TTLs, read every 10 as another pod would.
        for _ in range(30):
            await asyncio.sleep(10 * SCALE)
            await kw["on_read"]()
            status = await purge.read_status()
            seen.append((status and status["state"], await purge._take_job()))
        await kw["progress"]("vulnerability", 30)
        return {"routes": {}}

    assert await purge._take_job() is True
    status = purge.new_status("live", SimpleNamespace(id=ADMIN), resync=True)
    done = await purge.run_job(status, ADMIN, sessions=_Session, resync=_slow_source)

    assert len(seen) == 30
    assert all(state == "running" for state, _ in seen), seen
    assert not any(second for _, second in seen), "a second purge took the live job's lock"
    assert done["state"] == "done"
    assert not await redis.exists(intake_pause.JOB_LOCK_KEY) and not await redis.exists(intake_pause.ALIVE_KEY)


@pytest.mark.asyncio
async def test_a_lock_written_by_an_older_build_keeps_the_ttl_rule(redis: _ExpiringRedis) -> None:
    """A lock valued 1 (a pod of the previous build mid-rollout) has no liveness key: running while its
    status was written within the stale bound (#3140)."""
    await redis.set(intake_pause.JOB_LOCK_KEY, "1", ex=60)
    await purge._write_status(_resync_cut_on_another_pod())
    await asyncio.sleep((intake_pause.ALIVE_TTL_SECONDS // 3) * SCALE)
    assert (await purge.read_status())["state"] == "running"  # type: ignore[index]
    assert await purge._take_job() is False


@pytest.mark.asyncio
async def test_a_legacy_lock_whose_job_stopped_reads_interrupted_and_resumable_within_the_bound(
    redis: _ExpiringRedis,
) -> None:
    """#3140: a resync resumed on an older build, its pod gone in a rollout: the 2 h lock valued 1
    stays, the status stops moving, and the job reads interrupted once it is older than the bound."""
    await redis.set(intake_pause.JOB_LOCK_KEY, "1", ex=7200)
    await purge._write_status(_resync_cut_on_another_pod())
    intake_pause.LOCAL["status"] = None  # this pod never ran it
    assert (await purge.read_status())["state"] == "running"  # type: ignore[index]

    await asyncio.sleep((intake_pause.LEGACY_STALE_SECONDS + 2) * SCALE)
    assert await redis.get(intake_pause.JOB_LOCK_KEY) == "1"  # the legacy lock is still there
    read = await purge.read_status()
    assert read is not None and read["state"] == "failed" and read["interrupted"] is True
    assert not await intake_pause.job_running()
    assert purge.resume_view(read)["resumable"] is True
    # The resume takes the dead legacy lock over; a second taker is kept out.
    assert await purge._take_job() is True
    assert await redis.get(intake_pause.JOB_LOCK_KEY) == intake_pause.OWNER
    assert await purge._take_job() is False


@pytest.mark.asyncio
async def test_a_legacy_lock_whose_job_keeps_writing_stays_running_past_the_bound(redis: _ExpiringRedis) -> None:
    """#3140: a live job of an older build mid-rollout writes its progress: never read dead."""
    await redis.set(intake_pause.JOB_LOCK_KEY, "1", ex=7200)
    status = _resync_cut_on_another_pod()
    for _ in range(4):  # 4 x 40 test seconds, well past the bound, the status written each time
        await purge._write_status(status)
        intake_pause.LOCAL["status"] = None
        await asyncio.sleep(40 * SCALE)
        assert (await purge.read_status())["state"] == "running"  # type: ignore[index]
        assert await purge._take_job() is False


@pytest.fixture
def cleared(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def _audit(_sessions: Any, _actor: Any, answer: dict[str, Any]) -> None:
        rows.append(answer)

    monkeypatch.setattr(purge, "_audit_clear", _audit)
    return rows


@pytest.mark.asyncio
async def test_clearing_a_dead_legacy_lock_frees_the_resume(
    redis: _ExpiringRedis, cleared: list[dict[str, Any]]
) -> None:
    await redis.set(intake_pause.JOB_LOCK_KEY, "1", ex=7200)
    await redis.set(intake_pause.PAUSE_KEY, "1", ex=7200)
    await purge._write_status(_resync_cut_on_another_pod())
    intake_pause.LOCAL["status"] = None
    actor = SimpleNamespace(id=ADMIN, email="admin@test")
    with pytest.raises(purge.ClearLockRefusedError, match="older build"):
        await purge.clear_dead_lock(actor)  # its status was just written: live
    assert await redis.get(intake_pause.JOB_LOCK_KEY) == "1" and not cleared

    await asyncio.sleep((intake_pause.LEGACY_STALE_SECONDS + 2) * SCALE)
    answer = await purge.clear_dead_lock(actor)
    assert answer["lock"] == "1" and answer["pause"] == "1"
    assert not await redis.exists(intake_pause.JOB_LOCK_KEY) and not await redis.exists(intake_pause.PAUSE_KEY)
    assert answer["job"]["state"] == "failed" and answer["job"]["interrupted"] is True
    assert purge.resume_view(answer["job"])["resumable"] is True
    assert len(cleared) == 1


@pytest.mark.asyncio
async def test_clearing_is_refused_while_a_live_job_holds_its_liveness_key(
    redis: _ExpiringRedis, cleared: list[dict[str, Any]]
) -> None:
    live = "pod-b:9:cafebabe"
    await redis.set(intake_pause.JOB_LOCK_KEY, live, ex=7200)
    await redis.set(intake_pause.ALIVE_KEY, live, ex=intake_pause.ALIVE_TTL_SECONDS)
    with pytest.raises(purge.ClearLockRefusedError, match="liveness"):
        await purge.clear_dead_lock(SimpleNamespace(id=ADMIN, email="admin@test"))
    assert await redis.get(intake_pause.JOB_LOCK_KEY) == live and not cleared


def test_the_route_count_matches_the_progress_reports_of_one_resync() -> None:
    from app.services.ctem.scheduling import signal_resync as resync

    world = sum(1 for w in resync.ENTITY_WINDOWS)
    # world routes, then pir, third_party, aikido, github, openaev_findings, then the three passes.
    assert world + 5 + 3 == len(resync.route_keys())
