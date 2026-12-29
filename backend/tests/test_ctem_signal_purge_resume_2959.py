# SPDX-License-Identifier: Apache-2.0

"""#2959: a purge job reports its resume step truthfully and replays the kept manual signals first.

Once the delete step lifts the intake pause, the stored status reads ``step: resume`` with
``resume`` running (never ``step: purge`` with ``resume`` pending while intake runs), the
manual snapshot (#2880) is recorded before the refused signals (#2821), the refused replay
writes its progress and never blocks the job (a deadline per entry, a total budget, the rest
left to the background pass), and no step stays pending or running in an ended job.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import intake_pause, refused_replay
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.signals import signal_refused as refused

ORG = "00000000-0000-4000-8000-0000000000aa"
ADMIN = uuid.UUID("00000000-0000-4000-8000-000000000001")


class _Redis:
    """A Redis enough for the pause, the job status and the kept-signal hashes."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.data

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.data.get(key, {})

    async def hlen(self, key: str) -> int:
        return len(self.data.get(key, {}))

    async def hset(self, key: str, field: str, value: str) -> int:
        self.data.setdefault(key, {})[field] = value
        return 1

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    async def hdel(self, key: str, field: str) -> int:
        return int(self.data.get(key, {}).pop(field, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    return fake


def _entry(ref: str, via: str) -> str:
    return json.dumps(
        {
            "organization_id": ORG,
            "recorded_via": via,
            "recorded_by": "agent-1" if via == "tool" else "system",
            "signal": {
                "trigger_path": "new_vulnerability",
                "source_provider": "manual" if via == "tool" else "opencti",
                "subject_kind": "vulnerability",
                "subject_ref": ref,
                "lens": "world",
                "dedupe_key": f"{via}:{ref}",
            },
        }
    )


def _seed(redis: _Redis, *, manual: int, refused_: int) -> None:
    for i in range(manual):
        redis.data.setdefault(refused.MANUAL_KEY, {})[f"m{i}"] = _entry(f"CVE-MANUAL-{i}", "tool")
    for i in range(refused_):
        redis.data.setdefault(refused.KEY, {})[f"r{i}"] = _entry(f"CVE-REFUSED-{i}", "listener")


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def _sessions() -> _Session:
    return _Session()


def _patch_steps(monkeypatch: pytest.MonkeyPatch, redis: _Redis, seen: dict[str, Any]) -> None:
    """The delete step and the outside world stubbed; the kept-signal replay runs for real."""

    async def _cases(sessions: Any, actor_id: Any, *, progress: Any, **_kw: Any) -> int:
        return 0

    async def _signals(sessions: Any, *, progress: Any) -> int:
        return 0

    async def _raised(db: Any) -> dict[str, int]:
        return {}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _snapshot(sessions: Any) -> dict[str, int]:
        return {"kept": len(redis.data.get(refused.MANUAL_KEY, {})), "not_kept": 0}

    async def _reraise(_sessions: Any) -> int:
        return 0

    from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

    monkeypatch.setattr(purge, "purge_cases", _cases)
    monkeypatch.setattr(purge, "purge_signals", _signals)
    monkeypatch.setattr(purge, "clear_raised_state", _raised)
    monkeypatch.setattr(purge, "_audit", _noop)
    monkeypatch.setattr(purge, "_announce", _noop)
    monkeypatch.setattr(purge, "_hold_recompute", _noop)
    monkeypatch.setattr(purge, "snapshot_manual", _snapshot)

    async def _no_hand_made_cases(_sessions: Any) -> dict[str, Any]:
        return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}

    monkeypatch.setattr(purge, "keep_manual_cases", _no_hand_made_cases)
    monkeypatch.setattr(ctem_signal_resync, "reraise_held", _reraise)

    order: list[str] = seen.setdefault("order", [])
    stored: list[dict[str, Any]] = seen.setdefault("stored", [])

    async def _one(sessions: Any, entry: dict[str, Any]) -> None:
        ref = entry["signal"]["subject_ref"]
        if not order or order[-1] != ref:
            order.append(ref)
        # What another pod reads in Redis at this point.
        raw = redis.data.get(intake_pause.STATUS_KEY)
        stored.append(json.loads(raw) if raw else {})
        if ref in seen.get("hang", ()):
            await asyncio.Event().wait()

    monkeypatch.setattr(refused_replay, "_record_one", _one)


async def _resync(**_kw: Any) -> dict[str, Any]:
    return {"routes": {}}


@pytest.mark.asyncio
async def test_the_status_reads_resume_running_while_the_kept_signals_replay(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _patch_steps(monkeypatch, redis, seen)
    _seed(redis, manual=3, refused_=2000)
    assert await purge._take_job() is True
    status = purge.new_status("j2959", SimpleNamespace(id=ADMIN), resync=True)
    done = await purge.run_job(status, ADMIN, sessions=_sessions, resync=_resync)

    assert done["state"] == "done", done["error"]
    # Every replayed signal saw a stored status that tells the truth: intake runs, the job is on resume.
    assert len(seen["stored"]) == 2003
    for stored in seen["stored"]:
        assert stored["step"] == "resume" and stored["steps"]["resume"]["state"] == "running"
        assert stored["steps"]["purge"]["state"] == "done"
    # The progress of the refused replay is written while it runs.
    assert seen["stored"][-1]["steps"]["resume"]["counts"]["progress"]["total"] == 2000
    assert done["steps"]["resume"]["counts"]["progress"] == {"done": 2000, "total": 2000}
    assert done["steps"]["resume"]["counts"]["replayed"] == 2000


@pytest.mark.asyncio
async def test_the_manual_snapshot_is_replayed_before_the_refused_hash(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _patch_steps(monkeypatch, redis, seen)
    _seed(redis, manual=3, refused_=2000)
    status = purge.new_status("j2959m", SimpleNamespace(id=ADMIN), resync=True)
    done = await purge.run_job(status, ADMIN, sessions=_sessions, resync=_resync)

    assert done["state"] == "done", done["error"]
    assert seen["order"][:3] == ["CVE-MANUAL-0", "CVE-MANUAL-1", "CVE-MANUAL-2"]
    assert all(ref.startswith("CVE-REFUSED-") for ref in seen["order"][3:])
    # The manual counts are on resume at once, while the refused replay has not started yet.
    first_refused = seen["stored"][3]
    assert first_refused["steps"]["resume"]["counts"]["manual_replayed"] == 3
    assert done["steps"]["resync"]["counts"]["manual_replayed"] == 3
    assert redis.data[refused.MANUAL_KEY] == {} and redis.data[refused.KEY] == {}


@pytest.mark.asyncio
async def test_a_hanging_recording_hits_its_deadline_and_the_job_reaches_the_resync(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {"hang": {"CVE-REFUSED-1"}}
    _patch_steps(monkeypatch, redis, seen)
    monkeypatch.setattr(refused, "ENTRY_TIMEOUT_SECONDS", 0.05)
    _seed(redis, manual=1, refused_=3)
    reached: list[str] = []

    async def _resync_seen(**_kw: Any) -> dict[str, Any]:
        reached.append("resync")
        return {"routes": {}}

    status = purge.new_status("j2959h", SimpleNamespace(id=ADMIN), resync=True)
    done = await asyncio.wait_for(purge.run_job(status, ADMIN, sessions=_sessions, resync=_resync_seen), timeout=10)

    assert reached == ["resync"]
    assert done["state"] == "done", done["error"]
    assert done["steps"]["resume"]["counts"]["replayed"] == 2
    assert done["steps"]["resume"]["counts"]["left"] == 1
    # The cut entry stays kept for the background pass.
    assert list(redis.data[refused.KEY]) == ["r1"]


@pytest.mark.asyncio
async def test_past_its_budget_the_refused_replay_leaves_the_rest_to_the_background_pass(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _patch_steps(monkeypatch, redis, seen)
    monkeypatch.setattr(purge, "REFUSED_REPLAY_BUDGET_SECONDS", 0.0)
    _seed(redis, manual=2, refused_=50)
    status = purge.new_status("j2959b", SimpleNamespace(id=ADMIN), resync=False)
    done = await purge.run_job(status, ADMIN, sessions=_sessions)

    assert done["state"] == "done", done["error"]
    counts = done["steps"]["resume"]["counts"]
    # The manual snapshot is never held by the budget; the refused hash is left whole.
    assert counts["manual_replayed"] == 2 and counts["left"] == 50
    assert len(redis.data[refused.KEY]) == 50


@pytest.mark.asyncio
async def test_a_progress_report_that_fails_never_stops_the_replay(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _patch_steps(monkeypatch, redis, seen)
    _seed(redis, manual=0, refused_=3)

    async def _broken(done: int, total: int) -> None:
        raise ConnectionError("status store gone")

    counts = await refused_replay.replay(sessions=object(), progress=_broken)
    assert counts == {"recorded": 3, "dropped": 0, "left": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("resync", [True, False])
async def test_no_step_stays_pending_or_running_in_an_ended_job(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch, resync: bool
) -> None:
    seen: dict[str, Any] = {}
    _patch_steps(monkeypatch, redis, seen)

    async def _fail(sessions: Any, *, progress: Any) -> int:
        raise RuntimeError("database gone")

    monkeypatch.setattr(purge, "purge_signals", _fail)
    _seed(redis, manual=1, refused_=1)
    status = purge.new_status(f"j2959f{resync}", SimpleNamespace(id=ADMIN), resync=resync)
    done = await purge.run_job(status, ADMIN, sessions=_sessions, resync=_resync)

    assert done["state"] == "failed" and done["error"].startswith("purge: ")
    states = {name: step["state"] for name, step in done["steps"].items()}
    assert not {"pending", "running"} & set(states.values()), states
    assert states == {"pause": "done", "purge": "failed", "resync": "skipped", "resume": "done"}
    stored = json.loads(redis.data[intake_pause.STATUS_KEY])
    assert stored["state"] == "failed" and stored["step"] == "resume"
