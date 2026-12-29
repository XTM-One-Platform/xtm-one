# SPDX-License-Identifier: Apache-2.0

"""#2528: the purge of every CTEM signal: admin gate, intake pause, job order, resume after a failure."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.deps import get_current_user
from app.api.v1 import ctem_signals as api_module
from app.core.config import settings
from app.core.database import get_db
from app.services.ctem.cases import intake_pause, signal_record
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.signals import signals as ctem_signals

ADMIN = "00000000-0000-4000-8000-000000000001"
OPERATOR = "00000000-0000-4000-8000-000000000002"


class _Redis:
    """A Redis enough for the purge: set (nx, ex), get, exists, delete."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    return fake


# ── the intake pause ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_paused_intake_records_nothing_from_any_source(redis: _Redis) -> None:
    await purge.pause_intake()
    assert await intake_pause.intake_paused()
    signal = ctem_signals.SignalInput(
        trigger_path="new_exposure", source_provider="manual", subject_kind="asset", subject_ref="a.example"
    )
    for via in ("api", "tool", "listener"):
        with pytest.raises(ctem_signals.SignalIntakePausedError):
            # Refused before any write: the session is never touched.
            await signal_record.record_signal(
                None,  # type: ignore[arg-type]
                organization_id=uuid.uuid4(),
                signal=signal,
                recorded_via=via,
                recorded_by="system",
            )
    await purge.resume_intake()
    assert not await intake_pause.intake_paused() and redis.data == {}


@pytest.mark.asyncio
async def test_another_pod_sees_the_pause_through_redis(redis: _Redis) -> None:
    redis.data[intake_pause.PAUSE_KEY] = "1"
    assert await intake_pause.intake_paused()


@pytest.mark.asyncio
async def test_the_pause_fails_open_when_redis_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down() -> Any:
        raise ConnectionError("no redis")

    monkeypatch.setattr(redis_connection, "connect", _down)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    assert not await intake_pause.intake_paused()


@pytest.mark.asyncio
async def test_the_refusal_is_neutral_and_retryable(redis: _Redis) -> None:
    """#2820: a code and a delay a caller can act on; never the operation behind the pause."""
    await purge.pause_intake()
    signal = ctem_signals.SignalInput(
        trigger_path="new_exposure", source_provider="manual", subject_kind="asset", subject_ref="a.example"
    )
    with pytest.raises(ctem_signals.SignalIntakePausedError) as refused:
        await signal_record.record_signal(
            None,  # type: ignore[arg-type]
            organization_id=uuid.uuid4(),
            signal=signal,
            recorded_via="tool",
            recorded_by="system",
        )
    assert refused.value.code == "intake_busy" and refused.value.retry_after == 60
    assert str(refused.value) == ctem_signals.INTAKE_PAUSED_DETAIL
    await purge.resume_intake()


@pytest.mark.asyncio
async def test_live_intake_runs_during_the_resync(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    """#2820: paused for the delete step only; the resync runs beside live intake, the passes still wait."""
    calls: list[str] = []
    _patch_steps(monkeypatch, calls)
    seen: dict[str, bool] = {}

    async def _resync(**kw: Any) -> dict[str, Any]:
        seen["paused"] = await intake_pause.intake_paused()
        seen["paused_elsewhere"] = intake_pause.PAUSE_KEY in redis.data
        seen["job_running"] = await intake_pause.job_running()
        return {"routes": {}}

    assert await purge._take_job() is True
    status = purge.new_status("j20", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    done = await purge.run_job(status, uuid.UUID(ADMIN), sessions=_sessions, resync=_resync)
    assert done["state"] == "done", done["error"]
    # The delete step itself ran paused.
    assert calls[:2] == ["cases paused=True", "signals paused=True"]
    assert seen == {"paused": False, "paused_elsewhere": False, "job_running": True}
    assert not await intake_pause.job_running()


@pytest.mark.asyncio
async def test_the_resync_step_records_through_the_pause(redis: _Redis) -> None:
    await purge.pause_intake()
    token = intake_pause.RESYNC_BYPASS.set(True)
    try:
        assert intake_pause.RESYNC_BYPASS.get() is True
    finally:
        intake_pause.RESYNC_BYPASS.reset(token)
    assert intake_pause.RESYNC_BYPASS.get() is False
    await purge.resume_intake()


# ── the job ─────────────────────────────────────────────────────────────


def _patch_steps(monkeypatch: pytest.MonkeyPatch, calls: list[str], *, fail: str = "") -> None:
    async def _cases(sessions: Any, actor_id: Any, *, progress: Any, **_kw: Any) -> int:
        calls.append(f"cases paused={intake_pause.LOCAL['paused']}")
        if fail == "cases":
            raise RuntimeError("database gone")
        await progress(3)
        return 3

    async def _signals(sessions: Any, *, progress: Any) -> int:
        calls.append(f"signals paused={intake_pause.LOCAL['paused']}")
        await progress(4400)
        return 4400

    async def _raised(db: Any) -> dict[str, int]:
        calls.append("raised")
        return {"surface_hosts": 2}

    async def _audit(sessions: Any, actor_id: Any, status: dict[str, Any]) -> None:
        calls.append(f"audit {status['state']}")

    async def _announce(status: dict[str, Any]) -> None:
        calls.append("announce")

    monkeypatch.setattr(purge, "purge_cases", _cases)
    monkeypatch.setattr(purge, "purge_signals", _signals)
    monkeypatch.setattr(purge, "clear_raised_state", _raised)

    async def _snapshot(sessions: Any) -> dict[str, int]:
        return {"kept": 0, "not_kept": 0}

    async def _replay(sessions: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(purge, "_audit", _audit)
    monkeypatch.setattr(purge, "_announce", _announce)
    monkeypatch.setattr(purge, "snapshot_manual", _snapshot)

    async def _no_hand_made_cases(_sessions: Any) -> dict[str, Any]:
        return {"manual_cases_kept": 0, "manual_case_signals_kept": 0, "kept_case_ids": []}

    monkeypatch.setattr(purge, "keep_manual_cases", _no_hand_made_cases)
    monkeypatch.setattr(purge, "_replay_manual", _replay)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def _sessions() -> _Session:
    return _Session()


@pytest.mark.asyncio
async def test_the_job_runs_pause_purge_resume_in_order(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_steps(monkeypatch, calls)
    status = purge.new_status("j1", SimpleNamespace(id=uuid.UUID(ADMIN), email="a@x"), resync=False)
    done = await purge.run_job(status, uuid.UUID(ADMIN), sessions=_sessions)
    assert calls == ["cases paused=True", "signals paused=True", "raised", "audit done", "announce"]
    assert done["state"] == "done" and done["error"] is None
    assert done["steps"]["purge"] == {"state": "done", "counts": {"cases": 3, "signals": 4400, "surface_hosts": 2}}
    assert done["steps"]["resync"]["state"] == "skipped" and done["steps"]["resume"]["state"] == "done"
    assert not await intake_pause.intake_paused()


@pytest.mark.asyncio
async def test_intake_resumes_after_a_forced_failure(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_steps(monkeypatch, calls, fail="cases")
    status = purge.new_status("j2", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    done = await purge.run_job(status, uuid.UUID(ADMIN), sessions=_sessions)
    assert done["state"] == "failed" and done["error"].startswith("purge: ")
    # #2959: the resync the job never reached reads skipped, never pending in an ended job.
    assert done["steps"]["purge"]["state"] == "failed" and done["steps"]["resync"]["state"] == "skipped"
    assert done["steps"]["resume"]["state"] == "done"
    assert not await intake_pause.intake_paused() and intake_pause.PAUSE_KEY not in redis.data
    assert "audit failed" in calls and intake_pause.JOB_LOCK_KEY not in redis.data


@pytest.mark.asyncio
async def test_a_running_status_whose_job_lock_expired_reads_back_interrupted(redis: _Redis) -> None:
    """#2539: the pod restarted mid-job, the lock expired, the status was left running."""
    status = purge.new_status("j9", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=False)
    status["step"] = "purge"
    status["steps"]["pause"]["state"] = "done"
    status["steps"]["purge"] = {"state": "running", "counts": {"cases": 12}}
    await purge._write_status(status)
    assert intake_pause.JOB_LOCK_KEY not in redis.data

    read = await purge.read_status()
    assert read is not None and read["state"] == "failed" and read["interrupted"] is True
    assert read["error"] == purge.INTERRUPTED_ERROR
    assert read["steps"]["purge"] == {"state": "failed", "counts": {"cases": 12}}
    assert read["steps"]["pause"]["state"] == "done"
    # The intake pause expired with the lock: intake runs again, so the resume step is true as done.
    assert intake_pause.PAUSE_KEY not in redis.data
    assert read["intake_paused"] is False
    assert read["steps"]["resume"]["state"] == "done"


@pytest.mark.asyncio
async def test_an_interrupted_job_without_the_pause_skips_its_pending_resync(redis: _Redis) -> None:
    """#2539 UX B1: a resync that never started is skipped once intake runs again."""
    status = purge.new_status("j11", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    status["step"] = "purge"
    status["steps"]["pause"]["state"] = "done"
    status["steps"]["purge"]["state"] = "running"
    await purge._write_status(status)

    read = await purge.read_status()
    assert read is not None and read["interrupted"] is True and read["intake_paused"] is False
    assert read["steps"]["resync"]["state"] == "skipped"
    assert read["steps"]["resume"]["state"] == "done"


@pytest.mark.asyncio
async def test_an_interrupted_job_whose_pause_is_still_there_keeps_resume_pending(redis: _Redis) -> None:
    """#2539 UX B1: the pause key outlives the lock: intake is still paused and the status says so."""
    status = purge.new_status("j12", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    status["step"] = "purge"
    status["steps"]["pause"]["state"] = "done"
    status["steps"]["purge"]["state"] = "running"
    await purge._write_status(status)
    redis.data[intake_pause.PAUSE_KEY] = "1"

    read = await purge.read_status()
    assert read is not None and read["interrupted"] is True and read["intake_paused"] is True
    assert read["steps"]["resume"]["state"] == "pending"
    assert read["steps"]["resync"]["state"] == "pending"
    assert read["steps"]["purge"]["state"] == "failed"


@pytest.mark.asyncio
async def test_a_running_status_with_its_job_lock_stays_running(redis: _Redis) -> None:
    status = purge.new_status("j10", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=False)
    await purge._write_status(status)
    redis.data[intake_pause.JOB_LOCK_KEY] = "1"
    read = await purge.read_status()
    assert read is not None and read["state"] == "running" and "interrupted" not in read


@pytest.mark.asyncio
async def test_a_failed_resync_still_resumes_intake(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_steps(monkeypatch, calls)

    async def _resync(**kw: Any) -> dict[str, Any]:
        # #2820: the pause ends with the delete step; the job still runs, so the scheduled passes wait.
        assert intake_pause.RESYNC_BYPASS.get() is True and not await intake_pause.intake_paused()
        assert await intake_pause.job_running()
        await kw["progress"]("new_vulnerability", 12)
        raise RuntimeError("OpenCTI answered 502")

    assert await purge._take_job() is True  # the job lock start_job takes
    status = purge.new_status("j3", SimpleNamespace(id=uuid.UUID(ADMIN)), resync=True)
    done = await purge.run_job(status, uuid.UUID(ADMIN), sessions=_sessions, resync=_resync)
    assert done["state"] == "failed" and done["error"] == "resync: OpenCTI answered 502"
    assert done["steps"]["resync"]["counts"]["paths"] == {"new_vulnerability": 12}
    assert not await intake_pause.intake_paused() and intake_pause.RESYNC_BYPASS.get() is False


@pytest.mark.asyncio
async def test_one_job_at_a_time(redis: _Redis) -> None:
    assert await purge._take_job() is True
    assert await purge._take_job() is False
    await purge._release_job()
    assert await purge._take_job() is True


# ── the API ─────────────────────────────────────────────────────────────


@pytest.fixture
def client(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    app = FastAPI()
    app.include_router(api_module.router, prefix="/api/v1/ctem-signals")

    async def _db():
        yield SimpleNamespace()

    async def _user(request: Request):
        uid = request.headers.get("X-User", ADMIN)
        return SimpleNamespace(id=uuid.UUID(uid), is_admin=uid == ADMIN, email=f"{uid}@test")

    async def _right(_db: Any, user_id: Any) -> str | None:
        return "decide" if str(user_id) == OPERATOR else None

    async def _counts(_db: Any) -> dict[str, int]:
        return {"signals": 4400, "cases": 37}

    async def _artifact_counts(_db: Any) -> dict[str, int]:
        return {"opencti": 2, "openaev": 1}

    started: list[bool] = []

    async def _start(
        actor: Any,
        *,
        resync: bool,
        windows: Any = None,
        spans: Any = None,
        skip: Any = None,
        module_artifacts: str = "keep",
        keep_manual: bool = True,
    ) -> dict[str, Any]:
        if started:
            raise purge.PurgeBusyError(purge.BUSY_DETAIL)
        started.append(resync)
        return purge.new_status(
            "job",
            actor,
            resync=resync,
            windows=windows,
            spans=spans,
            skip=skip,
            module_artifacts=module_artifacts,
            keep_manual=keep_manual,
        )

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    monkeypatch.setattr("app.services.ctem.core.access.group_right", _right)
    monkeypatch.setattr(purge, "counts", _counts)
    monkeypatch.setattr(purge, "read_artifact_counts", _artifact_counts)
    monkeypatch.setattr(purge, "start", _start)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_a_non_admin_gets_403_on_both_routes(client: httpx.AsyncClient) -> None:
    async with client as http:
        read = await http.get("/api/v1/ctem-signals/purge", headers={"X-User": OPERATOR})
        start = await http.post("/api/v1/ctem-signals/purge", json={"confirm": "PURGE"}, headers={"X-User": OPERATOR})
    assert read.status_code == 403 and start.status_code == 403


@pytest.mark.asyncio
async def test_an_admin_reads_the_live_counts(client: httpx.AsyncClient) -> None:
    async with client as http:
        answer = await http.get("/api/v1/ctem-signals/purge")
    assert answer.status_code == 200
    body = answer.json()
    assert {k: body[k] for k in ("counts", "artifact_counts", "confirm_word", "job")} == {
        "counts": {"signals": 4400, "cases": 37},
        "artifact_counts": {"opencti": 2, "openaev": 1},
        "confirm_word": "PURGE",
        "job": None,
    }
    # #2578: the dialog draws one row per resync route with its default window.
    routes = {r["key"]: r for r in body["resync_routes"]}
    assert routes["vulnerability"]["default"] == 7 and routes["intrusion_set"]["default"] == 30
    assert routes["aikido"]["default"] is None and routes["attack_surface"]["windowed"] is False
    assert body["resync_max_days"] == 365
    # #3164: the dialog's read names the time of each of its reads.
    timing = answer.headers["Server-Timing"]
    assert all(f"{phase};dur=" in timing for phase in ("job", "counts", "artifacts"))


def test_the_pinned_signals_filter_is_uncorrelated() -> None:
    """#3164: the hand-made cases and their members are read once (``IN``), never per signal (``EXISTS``)."""
    from sqlalchemy import func, select
    from sqlalchemy.dialects import postgresql

    from app.models.ctem_signal import CtemSignal

    sql = str(
        select(func.count())
        .select_from(CtemSignal)
        .where(~purge._pinned_signals())
        .compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    )
    where = sql.split("WHERE", 1)[1]
    # The only EXISTS left is the hand-made test inside the IN subqueries, correlated to the case.
    assert where.count("EXISTS") == 2
    assert "ctem_signals.case_id IS NOT NULL" in where
    assert "CAST(ctem_signals.id AS VARCHAR) IN" in where


@pytest.mark.asyncio
async def test_the_purge_needs_the_typed_word_and_runs_one_job(client: httpx.AsyncClient) -> None:
    async with client as http:
        wrong = await http.post("/api/v1/ctem-signals/purge", json={"confirm": "purge please"})
        first = await http.post("/api/v1/ctem-signals/purge", json={"confirm": "PURGE"})
        second = await http.post("/api/v1/ctem-signals/purge", json={"confirm": "PURGE", "resync": True})
    assert wrong.status_code == 422
    assert first.status_code == 202 and first.json()["job"]["resync"] is False
    assert first.json()["job"]["steps"]["resync"]["state"] == "skipped"
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_clearing_a_dead_lock_needs_the_word_and_answers_409_on_a_live_job(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3140: administrators only, the typed word, 409 while a live job holds the lock."""
    answers: list[Exception | dict[str, Any]] = [
        purge.ClearLockRefusedError("A live purge job holds the lock"),
        {"lock": "1", "pause": None, "job": None},
    ]

    async def _clear(_actor: Any) -> dict[str, Any]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(purge, "clear_dead_lock", _clear)
    path = "/api/v1/ctem-signals/purge/clear-lock"
    async with client as http:
        denied = await http.post(path, json={"confirm": "UNLOCK"}, headers={"X-User": OPERATOR})
        wrong = await http.post(path, json={"confirm": "PURGE"})
        live = await http.post(path, json={"confirm": "UNLOCK"})
        done = await http.post(path, json={"confirm": "UNLOCK"})
    assert denied.status_code == 403 and wrong.status_code == 422
    assert live.status_code == 409 and "live purge job" in live.json()["detail"]
    assert done.status_code == 200 and done.json()["lock"] == "1" and done.json()["resume"]["resumable"] is False


@pytest.mark.asyncio
async def test_the_resync_windows_are_validated_and_carried_by_the_job(client: httpx.AsyncClient) -> None:
    """#2578: a bad window is a 422 before any job; a good one lands on the job with the defaults filled in."""
    async with client as http:
        bad = await http.post(
            "/api/v1/ctem-signals/purge",
            json={"confirm": "PURGE", "resync": True, "resync_windows": {"vulnerability": 0}},
        )
        unknown = await http.post(
            "/api/v1/ctem-signals/purge", json={"confirm": "PURGE", "resync": True, "resync_windows": {"x": 3}}
        )
        good = await http.post(
            "/api/v1/ctem-signals/purge",
            json={"confirm": "PURGE", "resync": True, "resync_windows": {"vulnerability": 3, "aikido": 90}},
        )
    assert bad.status_code == 422 and unknown.status_code == 422
    windows = good.json()["job"]["windows"]
    assert windows["vulnerability"] == 3 and windows["aikido"] == 90
    assert windows["malware"] == 30 and windows["github"] is None


@pytest.mark.asyncio
async def test_the_resync_sources_are_validated_and_carried_by_the_job(client: httpx.AsyncClient) -> None:
    """#2745: per-source ticks and hour windows land on the job as spans and skip; a bad one is a 422."""
    async with client as http:
        bad = await http.post(
            "/api/v1/ctem-signals/purge",
            json={"confirm": "PURGE", "resync": True, "resync_sources": {"vulnerability": {"unit": "weeks"}}},
        )
        good = await http.post(
            "/api/v1/ctem-signals/purge",
            json={
                "confirm": "PURGE",
                "resync": True,
                "resync_sources": {
                    "vulnerability": {"enabled": True, "window": 1, "unit": "hours"},
                    "malware": {"enabled": False},
                    "evidence_health": {"enabled": False},
                },
            },
        )
    assert bad.status_code == 422
    job = good.json()["job"]
    assert job["spans"]["vulnerability"] == 1 and "malware" not in job["spans"]
    assert job["skip"] == ["malware", "evidence_health"]
    assert job["windows"]["intrusion_set"] == 30
