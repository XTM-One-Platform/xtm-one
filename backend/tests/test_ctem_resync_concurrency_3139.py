# SPDX-License-Identifier: Apache-2.0

"""#3139: the purge resync gates its entities concurrently, within one bound, and reads its sources at once."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.config import settings
from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.integrations.providers.github import signal_resync as github_resync
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.scheduling import signal_resync as resync
from tests.test_ctem_signal_resync import NOW, _one_source, _Session


class _InFlight:
    """A recording point that takes *delay* per entity and counts how many run at once."""

    def __init__(self, delay: float = 0.005) -> None:
        self.delay = delay
        self.now = 0
        self.most = 0
        self.calls = 0

    async def __call__(self, *_a: Any, **_k: Any) -> bool:
        self.now += 1
        self.calls += 1
        self.most = max(self.most, self.now)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.now -= 1
        return True


def _many(count: int) -> Any:
    async def _gql(query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], None]:
        kind = variables["types"][0]
        total = count if kind == "Vulnerability" else 0
        start = int(variables["after"] or 0)
        size = min(variables["first"], total - start)
        edges = [
            {"node": {"id": f"v-{start + n}", "entity_type": kind, "name": f"CVE {start + n}"}} for n in range(size)
        ]
        end = start + size
        page = {"hasNextPage": end < total, "endCursor": str(end)}
        return {"stixCoreObjects": {"edges": edges, "pageInfo": page}}, None

    return _gql


@pytest.mark.asyncio
async def test_a_world_route_gates_its_entities_within_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ctem_signal_resync_concurrency", 6)
    _one_source(monkeypatch, _many(450))
    note = _InFlight()
    routes = await opencti_resync.resync_world(lambda: _Session(), now=NOW, note=note)
    assert routes["vulnerability"]["read"] == 450 and routes["vulnerability"]["recorded"] == 450
    assert note.calls == 450
    # Concurrent, never past the bound.
    assert note.most == 6


@pytest.mark.asyncio
async def test_a_bound_of_one_gates_one_after_another(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ctem_signal_resync_concurrency", 1)
    _one_source(monkeypatch, _many(30))
    note = _InFlight(delay=0)
    routes = await opencti_resync.resync_world(lambda: _Session(), now=NOW, note=note)
    assert routes["vulnerability"]["recorded"] == 30 and note.most == 1


@pytest.mark.parametrize(("raw", "expected"), [(0, 1), (-3, 1), (12, 12), (500, resync.MAX_CONCURRENCY), ("x", 12)])
def test_the_bound_is_clamped(monkeypatch: pytest.MonkeyPatch, raw: Any, expected: int) -> None:
    monkeypatch.setattr(settings, "ctem_signal_resync_concurrency", raw)
    assert resync.concurrency() == expected


@pytest.mark.asyncio
async def test_two_deliveries_of_one_subject_never_gate_together() -> None:
    """Dedupe stays safe: the second delivery of a subject sees what the first wrote."""
    gate = resync._Gate(8)
    order: list[str] = []

    def _call(tag: str) -> Any:
        async def _run() -> bool:
            order.append(f"start {tag}")
            await asyncio.sleep(0.01)
            order.append(f"end {tag}")
            return True

        return _run

    await asyncio.gather(
        gate.run("opencti:x", _call("a")), gate.run("opencti:x", _call("b")), gate.run("y", _call("c"))
    )
    a_and_b = [step for step in order if not step.endswith("c")]
    assert a_and_b == ["start a", "end a", "start b", "end b"]
    # The other subject ran beside them, and no lock is left behind.
    assert order.index("start c") < order.index("end a")
    assert gate._locks == {}


@pytest.mark.asyncio
async def test_a_failed_entity_costs_itself_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ctem_signal_resync_concurrency", 4)
    _one_source(monkeypatch, _many(20))

    async def _note(provider: str, event: str, payload: dict[str, Any], *, verified: bool) -> bool:
        if payload["data"]["name"] == "CVE 7":
            raise RuntimeError("database gone")
        return True

    routes = await opencti_resync.resync_world(lambda: _Session(), now=NOW, note=_note)
    assert routes["vulnerability"]["read"] == 20 and routes["vulnerability"]["recorded"] == 19


@pytest.mark.asyncio
async def test_a_cut_resync_cancels_the_entities_it_is_gating(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ctem_signal_resync_concurrency", 5)
    _one_source(monkeypatch, _many(50))
    started = asyncio.Event()
    cancelled: list[int] = []

    async def _note(*_a: Any, **_k: Any) -> bool:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise
        return True

    task = asyncio.create_task(opencti_resync.resync_world(lambda: _Session(), now=NOW, note=_note))
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(cancelled) == 5


@pytest.mark.asyncio
async def test_the_sources_are_read_at_the_same_time_and_each_reports_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PIR route ends while the world route still reads: sequential steps would never get there."""
    pir_done = asyncio.Event()

    async def _world(sessions: Any, *, windows: Any, on_route: Any = None, **_kw: Any) -> dict[str, Any]:
        await asyncio.wait_for(pir_done.wait(), 2)
        counts = {**resync.route_counts("vulnerability", windows), "read": 3, "recorded": 3}
        await on_route("vulnerability", counts)
        return {"vulnerability": counts}

    async def _pir(sessions: Any, *, windows: Any, **_kw: Any) -> dict[str, Any]:
        pir_done.set()
        return {**resync.route_counts("pir", windows), "read": 2, "recorded": 2}

    async def _nothing(sessions: Any, *, windows: Any, **_kw: Any) -> dict[str, Any]:
        return {"read": 0, "recorded": 0, "errors": []}

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(opencti_resync, "resync_world", _world)
    monkeypatch.setattr(opencti_resync, "resync_pir", _pir)
    monkeypatch.setattr(opencti_resync, "resync_third_party", _nothing)
    for source in (aikido_resync, github_resync, openaev_resync):
        monkeypatch.setattr(source, "resync_signals", _nothing)
    monkeypatch.setattr(resync, "resync_passes", _empty)
    monkeypatch.setattr(resync, "by_trigger_path", _empty)
    reports: list[tuple[str, int]] = []

    async def _progress(key: str, recorded: int) -> None:
        reports.append((key, recorded))

    out = await resync.resync(sessions=None, actor_id="admin-1", progress=_progress)  # type: ignore[arg-type]
    keys = [key for key, _ in reports]
    assert len(keys) == len(set(keys))
    assert set(keys) == {"vulnerability", "pir", "third_party", "aikido", "github", "openaev_findings"}
    assert keys.index("pir") < keys.index("vulnerability")
    assert dict(reports)["vulnerability"] == 3 and out["routes"]["pir"]["recorded"] == 2
    # The gate of this resync is gone once it ends.
    assert resync._GATE.get() is None
