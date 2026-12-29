# SPDX-License-Identifier: Apache-2.0

"""#2996: each resync world route reports as it ends, and a cut job keeps what each route did."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.integrations.providers.github import signal_resync as github_resync
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.scheduling import signal_resync as resync
from tests.test_ctem_purge_module_artifacts_2857 import ADMIN, _sessions, job  # noqa: F401 (fixture)
from tests.test_ctem_signal_resync import NOW, _one_source, _Session

WORLD = [w.key for w in resync.ENTITY_WINDOWS]


async def test_the_world_step_reports_each_route_before_it_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _gql(query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], None]:
        kind = variables["types"][0]
        edges = [{"node": {"id": f"{kind}-1", "entity_type": kind, "name": f"{kind} 1"}}]
        return {"stixCoreObjects": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None

    async def _note(*_a: Any, **_k: Any) -> bool:
        return True

    _one_source(monkeypatch, _gql)
    ended: list[tuple[str, int]] = []

    async def _on_route(key: str, counts: dict[str, Any]) -> None:
        ended.append((key, counts["read"]))

    routes = await opencti_resync.resync_world(lambda: _Session(), now=NOW, note=_note, on_route=_on_route)
    assert [key for key, _ in ended] == WORLD == list(routes)
    assert all(read == 1 for _, read in ended)


async def test_three_world_routes_move_the_progress_one_by_one(
    job: dict[str, Any],  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = WORLD[:3]
    seen: list[tuple[str, int, int | None]] = []
    status = purge.new_status("p", SimpleNamespace(id=ADMIN), resync=True)

    async def _world(sessions: Any, *, windows: Any, on_route: Any = None, **_kw: Any) -> dict[str, Any]:
        routes: dict[str, Any] = {}
        for n, key in enumerate(keys, start=1):
            routes[key] = {**resync.route_counts(key, windows), "read": n, "recorded": n}
            await on_route(key, routes[key])
            progress = status["steps"]["resync"]["counts"]["progress"]
            seen.append((key, progress["routes_done"], progress["eta_seconds"]))
        return routes

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _held(_sessions: Any) -> int:
        return 0

    async def _nothing_read(sessions: Any, *, windows: Any, **_kw: Any) -> dict[str, Any]:
        return {"read": 0, "recorded": 0, "errors": []}

    monkeypatch.setattr(opencti_resync, "resync_world", _world)
    for name in ("resync_pir", "resync_third_party"):
        monkeypatch.setattr(opencti_resync, name, _nothing_read)
    for source in (aikido_resync, github_resync, openaev_resync):
        monkeypatch.setattr(source, "resync_signals", _nothing_read)
    monkeypatch.setattr(resync, "resync_passes", _empty)
    monkeypatch.setattr(resync, "by_trigger_path", _empty)
    monkeypatch.setattr(resync, "reraise_held", _held)

    done = await purge.run_job(status, ADMIN, sessions=_sessions)
    assert done["state"] == "done", done["error"]
    assert [key for key, _, _ in seen] == keys
    assert [count for _, count, _ in seen] == [1, 2, 3]
    assert all(eta is not None for _, _, eta in seen)
    counts = done["steps"]["resync"]["counts"]
    # At the step's end the full route counts replace the per-route summary under the same key.
    assert counts["routes"][keys[2]].items() >= {"read": 3, "recorded": 3, "errors": []}.items()


async def test_a_job_cut_after_two_routes_keeps_them_and_names_the_restart(
    job: dict[str, Any],  # noqa: F811 (fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _held(_sessions: Any) -> int:
        return 0

    monkeypatch.setattr("app.services.ctem.scheduling.signal_resync.reraise_held", _held)
    first, second = WORLD[0], WORLD[1]

    async def _cut(*, progress: Any, on_counts: Any, **_kw: Any) -> dict[str, Any]:
        for n, key in enumerate((first, second), start=1):
            await on_counts(key, {"read": n * 10, "recorded": n, "errors": ["OpenCTI slow"] if n == 2 else []})
            await progress(key, n)
        raise asyncio.CancelledError

    status = purge.new_status("cut", SimpleNamespace(id=ADMIN), resync=True)
    with pytest.raises(asyncio.CancelledError):
        await purge.run_job(status, ADMIN, sessions=_sessions, resync=_cut)

    counts = status["steps"]["resync"]["counts"]
    assert counts["paths"] == {first: 1, second: 2}
    assert counts["routes"] == {
        first: {"read": 10, "recorded": 1, "errors": []},
        second: {"read": 20, "recorded": 2, "errors": ["OpenCTI slow"]},
    }
    missing = [key for key in resync.route_keys() if key not in (first, second)]
    assert counts["not_reached"] == missing
    assert status["state"] == "failed" and status["steps"]["resync"]["state"] == "failed"
    assert status["error"] == (
        f"resync: stopped by a platform restart before its end; routes not reached: {', '.join(missing)}"
    )


def test_a_cut_that_is_no_cancellation_keeps_the_plain_reason() -> None:
    status = purge.new_status("late", SimpleNamespace(id=ADMIN), resync=True)
    status["steps"]["resync"]["state"] = "running"
    purge._close_running_steps(status)
    assert status["error"] == "resync: stopped before its end"
    assert "not_reached" not in status["steps"]["resync"]["counts"]


def test_the_route_keys_are_every_progress_report() -> None:
    assert len(resync.route_keys()) == len(set(resync.route_keys()))
    assert set(resync.route_keys()) >= set(WORLD)
