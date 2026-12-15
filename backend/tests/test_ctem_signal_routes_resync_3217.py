# SPDX-License-Identifier: Apache-2.0

"""#3217: chosen resync routes replayed with no purge, so the signals already recorded are decided again."""

from __future__ import annotations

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
from tests.test_ctem_signal_purge import (OPERATOR,  # noqa: F401 (fixtures)
                                          client, redis)


class _Source:
    """A resync that records the routes it was asked to read."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    async def __call__(self, *, progress: Any, on_counts: Any, skip: Any = (), **_kw: Any) -> dict[str, Any]:
        routes: dict[str, Any] = {}
        for key in resync.ROUTE_KEYS:
            if key in set(skip or ()):
                continue
            counts = {"read": 3, "recorded": 3, "errors": []}
            routes[key] = counts
            await on_counts(key, counts)
            await progress(key, 3)
            self.ran.append(key)
        return {"routes": routes, "skip": sorted(skip or ()), "by_path": {}}


def test_the_plan_skips_every_route_but_the_chosen_ones() -> None:
    planned = purge.routes_plan(["openaev_findings"])
    assert planned["routes"] == ["openaev_findings"]
    assert set(planned["skip"]) == set(resync.ROUTE_KEYS) - {"openaev_findings"}
    assert "openaev_findings" in planned["spans"]


def test_the_plan_takes_a_window_for_a_chosen_route_only() -> None:
    planned = purge.routes_plan(["vulnerability"], {"vulnerability": {"window": 12, "unit": "hours"}})
    assert planned["spans"]["vulnerability"] == 12
    with pytest.raises(resync.WindowError, match="not chosen"):
        purge.routes_plan(["vulnerability"], {"malware": {"window": 2}})


@pytest.mark.parametrize("routes", [[], ["nope"], ["  "]])
def test_the_plan_refuses_no_route_or_an_unknown_one(routes: list[str]) -> None:
    with pytest.raises(resync.WindowError):
        purge.routes_plan(routes)


async def test_the_resync_deletes_nothing_and_reports_what_moved(
    job: dict[str, Any],  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deletes: list[str] = []
    reraised: list[int] = []
    audited: list[dict[str, Any]] = []

    async def _no_delete(*_a: Any, **_k: Any) -> int:
        deletes.append("delete")
        return 0

    async def _reraise(_sessions: Any) -> dict[str, Any]:
        reraised.append(1)
        return {}

    reads = iter([{"to_validate/subject_unresolved": 5}, {"to_validate/subject_unresolved": 1, "confirmed": 4}])

    async def _counts(_sessions: Any) -> dict[str, int]:
        return next(reads)

    async def _audit(_sessions: Any, _actor: Any, status: dict[str, Any]) -> None:
        audited.append(status)

    monkeypatch.setattr(purge, "purge_cases", _no_delete)
    monkeypatch.setattr(purge, "purge_signals", _no_delete)
    monkeypatch.setattr(resync, "reraise_held", _reraise)
    monkeypatch.setattr(purge, "_state_counts", _counts)
    monkeypatch.setattr(purge, "_audit_routes", _audit)
    source = _Source()
    actor = SimpleNamespace(id=ADMIN, email="admin@test")
    planned = purge.routes_plan(["openaev_findings"])
    status = purge.new_status("r", actor, resync=True, spans=planned["spans"], skip=planned["skip"])
    status.update(kind=purge.RESYNC_KIND, routes=planned["routes"])

    done = await purge.run_routes_resync(status, ADMIN, sessions=_sessions, resync=source)

    assert deletes == [] and reraised == []
    assert source.ran == ["openaev_findings"]
    assert done["state"] == "done" and done["error"] is None
    counts = done["steps"]["resync"]["counts"]
    assert counts["moved"] == {"confirmed": 4, "to_validate/subject_unresolved": -4}
    assert list(counts["paths"]) == ["openaev_findings"]
    assert audited and audited[0]["kind"] == purge.RESYNC_KIND
    # Nothing to resume: every chosen route ended (#4290: a cut one resumes, see test_..._4290).
    routes, why = purge.resumable(done)
    assert routes == [] and "ended done" in why


async def test_a_running_job_refuses_the_resync_and_the_resync_holds_the_lock(
    redis: Any,  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    async def _run(status: dict[str, Any], _actor_id: Any, **_k: Any) -> dict[str, Any]:
        started.append(status["id"])
        return status

    monkeypatch.setattr(purge, "run_routes_resync", _run)
    actor = SimpleNamespace(id=ADMIN, email="admin@test")
    status = await purge.start_routes_resync(actor, purge.routes_plan(["openaev_findings"]))
    assert status["kind"] == purge.RESYNC_KIND and status["routes"] == ["openaev_findings"]
    assert status["steps"]["pause"]["state"] == "skipped" and status["steps"]["purge"]["state"] == "skipped"
    # The job lock is held until the job ends: a second resync and a purge are refused.
    with pytest.raises(purge.ResyncRefusedError, match="already running"):
        await purge.start_routes_resync(actor, purge.routes_plan(["github"]))
    with pytest.raises(purge.PurgeBusyError):
        await purge.start(actor, resync=False)


async def test_the_route_needs_an_admin_and_the_word(client: httpx.AsyncClient) -> None:  # noqa: F811
    body = {"routes": ["openaev_findings"], "confirm": "RESYNC"}
    async with client as http:
        other = await http.post("/api/v1/ctem-signals/resync", json=body, headers={"X-User": OPERATOR})
        wrong = await http.post("/api/v1/ctem-signals/resync", json={**body, "confirm": "PURGE"})
        unknown = await http.post("/api/v1/ctem-signals/resync", json={**body, "routes": ["nope"]})
    assert other.status_code == 403
    assert wrong.status_code == 422
    assert unknown.status_code == 422 and "unknown resync route" in unknown.json()["detail"]


async def test_the_tool_takes_routes_asks_a_person_and_checks_the_word(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[dict[str, Any]] = []

    async def _start(actor: Any, planned: dict[str, Any]) -> dict[str, Any]:
        started.append(planned)
        return {"id": "r", "kind": purge.RESYNC_KIND}

    class _Db:
        async def __aenter__(self) -> _Db:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def get(self, _model: Any, _id: Any) -> Any:
            return SimpleNamespace(id=ADMIN, email="admin@test", is_admin=True)

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ADMIN)

    monkeypatch.setattr(purge, "start_routes_resync", _start)
    monkeypatch.setattr("app.core.database.async_session", _Db)
    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    defs, executor = build_ctem_admin_tools(user_id=str(ADMIN))
    tool = {d.name: d for d in defs}[RESUME_RESYNC_TOOL]
    assert tool.always_ask and not tool.read_only
    run: Any = executor.handler(RESUME_RESYNC_TOOL)
    wrong = str(await run(routes=["openaev_findings"], confirm="PURGE"))
    unknown = str(await run(routes=["nope"], confirm="RESYNC"))
    answer = str(await run(routes=["openaev_findings"], confirm="RESYNC"))
    # #4290: the windows the caller passes reach the plan, never the route defaults.
    windowed = str(
        await run(routes=["vulnerability"], confirm="RESYNC", sources={"vulnerability": {"window": 9, "unit": "days"}})
    )
    stray = str(await run(routes=["vulnerability"], confirm="RESYNC", sources={"malware": {"window": 2}}))
    assert '"kind": "resync"' in windowed and stray.startswith("Refused:") and "not chosen" in stray
    assert started[-1]["spans"]["vulnerability"] == 216
    started.pop()
    assert wrong.startswith("Refused: confirm must be RESYNC")
    assert unknown.startswith("Refused: unknown resync route")
    assert '"kind": "resync"' in answer
    assert [p["routes"] for p in started] == [["openaev_findings"]]
