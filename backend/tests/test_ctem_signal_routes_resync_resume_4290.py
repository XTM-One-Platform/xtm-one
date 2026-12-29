# SPDX-License-Identifier: Apache-2.0

"""#4290: a cut resync of chosen routes resumes on its unfinished routes with its own plan; honest progress."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.scheduling import signal_resync as resync
from tests.test_ctem_purge_module_artifacts_2857 import ADMIN, _sessions, job  # noqa: F401 (fixture)

WORLD = [w.key for w in resync.ENTITY_WINDOWS]
NINE_DAYS = {"window": 9, "unit": "days"}


class _Source:
    """A routes resync: reads each chosen route, skips the ones it is told to, can be cut mid-route."""

    def __init__(self, *, skipped: tuple[str, ...] = (), cut_in: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.skipped = set(skipped)
        self.cut_in = cut_in

    async def __call__(
        self, *, progress: Any, on_counts: Any, on_read: Any, spans: Any, skip: Any = (), **_kw: Any
    ) -> dict[str, Any]:
        self.calls.append({"spans": dict(spans or {}), "skip": sorted(skip or ())})
        routes: dict[str, Any] = {}
        for key in resync.route_keys():
            if key in set(skip or ()):
                continue
            if key in self.skipped:
                counts: dict[str, Any] = {
                    "read": 0,
                    "recorded": 0,
                    "errors": [],
                    "skipped": opencti_resync.LISTENER_OFF,
                }
            else:
                token = resync._ROUTE.set(key)
                try:
                    for _ in range(4):
                        await on_read()
                    if key == self.cut_in:
                        raise asyncio.CancelledError
                finally:
                    resync._ROUTE.reset(token)
                counts = {"read": 4, "recorded": 2, "errors": []}
            routes[key] = counts
            await on_counts(key, counts)
            await progress(key, int(counts["recorded"]))
        return {"routes": routes, "skip": sorted(skip or ()), "by_path": {}}


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _nothing(*_a: Any, **_k: Any) -> Any:
        return None

    async def _counts(_sessions: Any) -> dict[str, int]:
        return {}

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a resync of chosen routes raises no held signal")

    monkeypatch.setattr(purge, "_audit_routes", _nothing)
    monkeypatch.setattr(purge, "_audit_resume", _nothing)
    monkeypatch.setattr(purge, "_state_counts", _counts)
    monkeypatch.setattr(resync, "reraise_held", _never)


def _routes_status(routes: list[str], sources: dict[str, Any] | None = None) -> dict[str, Any]:
    planned = purge.routes_plan(routes, sources)
    status = purge.new_status(
        "r",
        SimpleNamespace(id=ADMIN),
        resync=True,
        windows=planned["windows"],
        spans=planned["spans"],
        skip=planned["skip"],
    )
    status.update(kind=purge.RESYNC_KIND, routes=planned["routes"])
    for name in ("pause", "purge"):
        status["steps"][name]["state"] = "skipped"
    return status


async def test_a_cut_routes_resync_resumes_its_unfinished_routes_on_its_own_windows(
    job: dict[str, Any],  # noqa: F811 (fixture)
    quiet: None,
) -> None:
    chosen = WORLD[:4]
    status = _routes_status(chosen, {key: NINE_DAYS for key in chosen})
    assert all(status["spans"][key] == 216 for key in chosen)
    source = _Source(cut_in=chosen[2])
    with pytest.raises(asyncio.CancelledError):
        await purge.run_routes_resync(status, ADMIN, sessions=_sessions, resync=source)

    routes, why = purge.resumable(status)
    assert routes == chosen[2:], why
    assert purge.resume_view(status)["resumable"] is True
    reopened = purge._reopen_resync(status, SimpleNamespace(id=ADMIN, email="admin@test"), routes)
    source.cut_in = None
    done = await purge.run_resume(reopened, ADMIN, sessions=_sessions, resync=source)

    assert done["state"] == "done" and done["error"] is None
    # Only the unfinished routes run again, on the 216 h the administrator chose, never the defaults.
    replay = source.calls[-1]
    assert set(chosen[:2]) <= set(replay["skip"])
    assert {key: replay["spans"][key] for key in chosen[2:]} == {key: 216 for key in chosen[2:]}
    assert done["spans"] == status["spans"] and done["kind"] == purge.RESYNC_KIND
    states = done["steps"]["resync"]["counts"]["route_states"]
    assert {key: states[key]["state"] for key in chosen} == dict.fromkeys(chosen, "done")
    assert purge.resumable(done)[0] == []


async def test_a_cut_mid_route_keeps_its_reads_on_that_route_and_names_every_route(
    job: dict[str, Any],  # noqa: F811 (fixture)
    quiet: None,
) -> None:
    chosen = WORLD[:4]
    status = _routes_status(chosen)
    with pytest.raises(asyncio.CancelledError):
        await purge.run_routes_resync(status, ADMIN, sessions=_sessions, resync=_Source(cut_in=chosen[1]))

    counts = status["steps"]["resync"]["counts"]
    assert sum(int(r["read"]) for r in counts["routes"].values()) == counts["progress"]["read"] == 8
    assert counts["routes"][chosen[1]]["state"] == "interrupted"
    states = {key: value["state"] for key, value in counts["route_states"].items()}
    assert states == {chosen[0]: "done", chosen[1]: "interrupted", chosen[2]: "not_reached", chosen[3]: "not_reached"}
    # A routes resync names only its chosen routes as not reached, and its own way back.
    assert counts["not_reached"] == chosen[1:]
    assert status["finished_at"] is not None


async def test_skipped_routes_are_counted_apart_never_as_done(
    job: dict[str, Any],  # noqa: F811 (fixture)
    quiet: None,
) -> None:
    chosen = [*WORLD[:6], "pir", "aikido", "github", "openaev_findings"]
    status = _routes_status(chosen)
    starts: list[dict[str, Any]] = []
    source = _Source(skipped=("aikido", "github", "openaev_findings"))

    async def _first(**kw: Any) -> dict[str, Any]:
        # The progress as the resync starts, before any route ended.
        starts.append(dict(status["steps"]["resync"]["counts"]["progress"]))
        return await source(**kw)

    done = await purge.run_routes_resync(status, ADMIN, sessions=_sessions, resync=_first)

    assert starts[0]["routes_done"] == 0 and starts[0]["routes_skipped"] == 0
    assert starts[0]["routes_total"] == 10
    progress = done["steps"]["resync"]["counts"]["progress"]
    assert progress["routes_skipped"] == 3 and progress["routes_done"] == 7 and progress["routes_total"] == 10
    states = done["steps"]["resync"]["counts"]["route_states"]
    assert states["aikido"] == {"state": "skipped", "reason": opencti_resync.LISTENER_OFF}


def test_an_interrupted_resync_of_routes_names_a_resume_and_has_an_end() -> None:
    status = _routes_status(WORLD[:2])
    status["step"] = "resync"
    status["steps"]["resync"]["state"] = "running"
    status["written_at"] = "2026-12-08T13:09:00+00:00"
    read = purge._interrupted(status, paused=False)
    assert read["error"] == purge.RESYNC_INTERRUPTED_ERROR and "new purge" not in read["error"]
    assert read["finished_at"] == "2026-12-08T13:09:00+00:00"
    assert {v["state"] for v in read["steps"]["resync"]["counts"]["route_states"].values()} == {"not_reached"}
    purged = purge.new_status("p", SimpleNamespace(id=ADMIN), resync=False)
    assert purge._interrupted(purged, paused=False)["error"] == purge.INTERRUPTED_ERROR


def test_a_routes_resync_that_ended_done_has_nothing_to_resume() -> None:
    status = _routes_status(WORLD[:2])
    status["state"] = "done"
    routes, why = purge.resumable(status)
    assert routes == [] and "ended done" in why


def test_the_progress_counts_skipped_routes_apart() -> None:
    status = purge.new_status("p", SimpleNamespace(id=ADMIN), resync=True)
    tracker = purge.ResyncProgress(status, total=10)
    for key in ("a", "b", "c"):
        tracker.route_done(key, skipped=True)
    progress = status["steps"]["resync"]["counts"]["progress"]
    assert progress["routes_done"] == 0 and progress["routes_skipped"] == 3 and progress["eta_seconds"] is None
    tracker.route_done("d")
    progress = status["steps"]["resync"]["counts"]["progress"]
    assert progress["routes_done"] == 1 and progress["eta_seconds"] is not None


def test_the_plan_takes_the_sources_the_tool_passes() -> None:
    planned = purge.routes_plan(["vulnerability", "malware"], {"vulnerability": NINE_DAYS, "malware": NINE_DAYS})
    assert planned["spans"]["vulnerability"] == 216 and planned["spans"]["malware"] == 216
