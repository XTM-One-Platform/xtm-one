# SPDX-License-Identifier: Apache-2.0

"""#3058: a cut resync of a signals purge resumes on the routes it did not reach, deleting nothing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.services import ctem_signal_purge as purge
from app.services import ctem_signal_resync as resync
from app.services.builtin_tools.ctem_admin import (RESUME_RESYNC_TOOL,
                                                   build_ctem_admin_tools)
from tests.test_ctem_purge_module_artifacts_2857 import (  # noqa: F401 (fixture)
    ADMIN, _sessions, job)
from tests.test_ctem_signal_purge import client, redis  # noqa: F401 (fixtures)

WORLD = [w.key for w in resync.WINDOWS if w.entity_type]


class _Source:
    """A resync that records what each call was asked to read, and can be cut after N routes."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.cut_after: int | None = None

    async def __call__(self, *, progress: Any, on_counts: Any, skip: Any = (), **_kw: Any) -> dict[str, Any]:
        ran: list[str] = []
        self.calls.append(ran)
        routes: dict[str, Any] = {}
        for key in resync.ROUTE_KEYS:
            if key in set(skip or ()):
                continue
            if self.cut_after is not None and len(ran) == self.cut_after:
                raise asyncio.CancelledError
            counts = {"read": 2, "recorded": 1, "errors": []}
            routes[key] = counts
            await on_counts(key, counts)
            await progress(key, 1)
            ran.append(key)
        return {"routes": routes, "skip": sorted(skip or ()), "by_path": {}}


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []

    async def _held(_sessions: Any) -> int:
        seen.append(1)
        return 0

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(resync, "reraise_held", _held)
    monkeypatch.setattr(purge, "_audit_resume", _nothing)
    return seen


async def _cut_job(source: _Source, after: int) -> dict[str, Any]:
    """A purge with resync whose resync a restart cut after *after* routes."""
    source.cut_after = after
    status = purge.new_status("cut", SimpleNamespace(id=ADMIN), resync=True)
    with pytest.raises(asyncio.CancelledError):
        await purge.run_job(status, ADMIN, sessions=_sessions, resync=source)
    return status


async def _resume(status: dict[str, Any], source: _Source) -> dict[str, Any]:
    routes, why = purge.resumable(status)
    assert routes, why
    reopened = purge._reopen_resync(status, SimpleNamespace(id=ADMIN, email="admin@test"), routes)
    return await purge.run_resume(reopened, ADMIN, sessions=_sessions, resync=source)


async def test_a_resync_cut_after_five_routes_resumes_on_the_rest_only(
    job: dict[str, Any],  # noqa: F811 (fixture)
    held: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _Source()
    status = await _cut_job(source, 5)
    assert status["state"] == "failed" and status["steps"]["resync"]["state"] == "failed"
    first = list(status["steps"]["resync"]["counts"]["paths"])
    assert first == list(resync.ROUTE_KEYS[:5])
    routes, _ = purge.resumable(status)
    assert routes == list(resync.ROUTE_KEYS[5:])

    deletes: list[str] = []

    async def _no_delete(*_a: Any, **_k: Any) -> int:
        deletes.append("delete")
        return 0

    monkeypatch.setattr(purge, "purge_cases", _no_delete)
    monkeypatch.setattr(purge, "purge_signals", _no_delete)
    source.cut_after = None
    done = await _resume(status, source)

    assert deletes == []
    assert source.calls[-1] == list(resync.ROUTE_KEYS[5:])
    assert done["state"] == "done" and done["error"] is None
    counts = done["steps"]["resync"]["counts"]
    assert set(counts["paths"]) == set(resync.ROUTE_KEYS)
    # The finished routes keep the counts their own run wrote, the skip stays the job's plan.
    assert set(counts["routes"]) >= set(resync.ROUTE_KEYS[:5])
    assert counts["skip"] == []
    assert counts["progress"]["routes_done"] == resync.ROUTE_COUNT
    # The held signals were raised once, by the cut run, never again.
    assert len(held) == 1
    # The reason the run before stopped stays readable.
    (resume,) = done["resumes"]
    assert resume["cancelled"] is True and resume["error"].startswith("resync: stopped by a platform restart")
    assert resume["not_reached"] == list(resync.ROUTE_KEYS[5:])
    assert not purge.resumable(done)[0]


async def test_a_resume_cut_again_stays_resumable_on_the_union(
    job: dict[str, Any],  # noqa: F811 (fixture)
    held: list[int],
) -> None:
    source = _Source()
    status = await _cut_job(source, 3)
    source.cut_after = 4
    routes, _ = purge.resumable(status)
    reopened = purge._reopen_resync(status, SimpleNamespace(id=ADMIN), routes)
    with pytest.raises(asyncio.CancelledError):
        await purge.run_resume(reopened, ADMIN, sessions=_sessions, resync=source)
    assert reopened["state"] == "failed" and reopened["steps"]["resync"]["state"] == "failed"
    assert list(reopened["steps"]["resync"]["counts"]["paths"]) == list(resync.ROUTE_KEYS[:7])
    left, why = purge.resumable(reopened)
    assert left == list(resync.ROUTE_KEYS[7:]), why
    assert "routes not reached" in reopened["error"]


def _job(**over: Any) -> dict[str, Any]:
    status = purge.new_status("j", SimpleNamespace(id=ADMIN), resync=True)
    status["steps"]["purge"]["state"] = "done"
    status["steps"]["resync"]["state"] = "failed"
    status["steps"]["resync"]["counts"]["paths"] = {WORLD[0]: 1}
    status["state"] = "failed"
    status["error"] = "resync: stopped before its end"
    status.update(over)
    return status


@pytest.mark.parametrize(
    ("job_", "why"),
    [
        (None, "No purge job ran yet"),
        ({**_job(), "state": "running"}, purge.BUSY_DETAIL),
        ({**_job(), "state": "done"}, "ended done"),
        (_job(resync=False), "had no resync"),
    ],
)
def test_what_cannot_resume_says_why(job_: dict[str, Any] | None, why: str) -> None:
    routes, reason = purge.resumable(job_)
    assert routes == [] and why in reason
    view = purge.resume_view(job_)
    assert view["resumable"] is False and why in view["why_not"]


def test_unticked_routes_are_not_resumed() -> None:
    routes, _ = purge.resumable(_job(skip=[WORLD[1]]))
    assert WORLD[0] not in routes and WORLD[1] not in routes and WORLD[2] in routes


async def test_the_resume_is_refused_and_nothing_runs(
    redis: Any,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("ran")

    monkeypatch.setattr(purge, "run_resume", _never)
    actor = SimpleNamespace(id=ADMIN, email="admin@test")
    with pytest.raises(purge.ResumeRefusedError, match="No purge job"):
        await purge.resume_resync(actor, "j")
    await purge._write_status({**_job(), "state": "done"})
    with pytest.raises(purge.ResumeRefusedError, match="ended done"):
        await purge.resume_resync(actor, "j")
    await purge._write_status(_job())
    with pytest.raises(purge.ResumeRefusedError, match="not the last purge job"):
        await purge.resume_resync(actor, "other")
    assert await purge._take_job() is True
    with pytest.raises(purge.ResumeRefusedError, match="already running"):
        await purge.resume_resync(actor, "j")


async def test_the_route_needs_the_word_and_refuses_with_409(client: httpx.AsyncClient) -> None:  # noqa: F811
    async with client as http:
        read = await http.get("/api/v1/ctem-signals/purge")
        wrong = await http.post("/api/v1/ctem-signals/purge/resume-resync", json={"job_id": "j", "confirm": "PURGE"})
        none = await http.post("/api/v1/ctem-signals/purge/resume-resync", json={"job_id": "j", "confirm": "RESYNC"})
    assert read.json()["resume"] == {
        "resumable": False,
        "routes": [],
        "why_not": "No purge job ran yet: there is no resync to resume.",
        "confirm_word": "RESYNC",
    }
    assert wrong.status_code == 422
    assert none.status_code == 409 and "No purge job" in none.json()["detail"]


async def test_the_tool_asks_a_person_and_checks_the_word() -> None:
    defs, executor = build_ctem_admin_tools(user_id="")
    tool = {d.name: d for d in defs}[RESUME_RESYNC_TOOL]
    assert tool.always_ask and not tool.read_only
    # #3217: routes instead of job_id replays those routes with no purge, so job_id is optional.
    assert tool.input_schema["required"] == ["confirm"]
    # #4290: sources sets the windows of the routes replayed.
    assert set(tool.input_schema["properties"]) == {"job_id", "confirm", "routes", "sources"}
    assert executor.handler(RESUME_RESYNC_TOOL) is not None
