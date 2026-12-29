# SPDX-License-Identifier: Apache-2.0

"""#6288 slice 2: the worker's background work split across child processes sized from the container's CPUs.

One child runs the CTEM passes' cycle, the due syncs and the heartbeat; ``CPUs - 1`` children drain the signal
inbox side by side, so a burst of deliveries never holds the interpreter that decides the new-signal recheck.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services import background_process as bp
from app.services import background_role
from app.services.ctem.scheduling import background_passes as passes


def test_the_plan_gives_the_passes_one_child_and_the_inbox_the_other_cpus() -> None:
    passes_only = frozenset({background_role.PASSES})
    inbox_only = frozenset({background_role.INBOX})
    inbox_side = frozenset({background_role.INBOX_SIDE})
    assert bp.plan(cpus=2) == [passes_only, inbox_only]
    assert bp.plan(cpus=3) == [passes_only, inbox_only, inbox_side]
    assert bp.plan(cpus=4) == [passes_only, inbox_only, inbox_side, inbox_side]
    # A forced child on one CPU still splits the work in two, never zero inbox drains.
    assert bp.plan(cpus=1) == [passes_only, inbox_only]
    # Each child holds a database pool: the inbox children are capped.
    assert len(bp.plan(cpus=64)) == 1 + bp.MAX_INBOX_PROCESSES


def test_6297_the_memory_limit_bounds_the_inbox_children() -> None:
    gib = 1024**3
    passes_only = frozenset({background_role.PASSES})
    inbox_only = frozenset({background_role.INBOX})
    inbox_side = frozenset({background_role.INBOX_SIDE})
    # 2 GiB: room for 3 children beside the SAQ process, so the passes and two inbox drains.
    assert bp.plan(cpus=8, memory_bytes=2 * gib) == [passes_only, inbox_only, inbox_side]
    # A forced child on a 1 GiB pod still runs the passes and one inbox drain, never zero.
    assert bp.plan(cpus=8, memory_bytes=gib) == [passes_only, inbox_only]
    # No limit: the CPUs alone size the split, as before.
    assert len(bp.plan(cpus=8, memory_bytes=None)) == 1 + bp.MAX_INBOX_PROCESSES
    assert len(bp.plan(cpus=2, memory_bytes=8 * gib)) == 2


def test_exactly_one_child_holds_the_heartbeat() -> None:
    for cpus in (1, 2, 4, 16):
        holders = [parts for parts in bp.plan(cpus=cpus) if background_role.PASSES in parts]
        assert len(holders) == 1


def test_exactly_one_child_keeps_the_signal_inbox_pass_run_record() -> None:
    # ctem_pass_runs.track keeps one record per pass name: two tracked drains would overwrite each other.
    for cpus in (1, 2, 3, 4, 16):
        trackers = [parts for parts in bp.plan(cpus=cpus) if background_role.INBOX in parts]
        assert len(trackers) == 1


def test_a_child_gets_its_parts_by_name_and_argument() -> None:
    child: Any = bp._new_child(frozenset({background_role.INBOX}))
    assert child.name == "xtmone-background-inbox"
    assert child._args == (("inbox",),)


@pytest.fixture
def no_loops(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"ctem": asyncio.Event(), "inbox": asyncio.Event(), "said": 0, "cleared": 0}

    async def ctem_loop(role: str = "web") -> None:
        seen["ctem"].set()
        await asyncio.Event().wait()

    async def inbox_loop() -> None:
        seen["inbox"].set()
        await asyncio.Event().wait()

    async def say() -> None:
        seen["said"] += 1

    async def clear() -> None:
        seen["cleared"] += 1

    async def nothing() -> int:
        return 0

    monkeypatch.setattr(passes, "run_loop", ctem_loop)
    monkeypatch.setattr(passes, "run_signal_inbox_loop", inbox_loop)
    monkeypatch.setattr(passes, "_inbox_elsewhere", False)
    monkeypatch.setattr(passes, "_tracks_signal_inbox", True)
    monkeypatch.setattr(background_role, "say_worker_holds_it", say)
    monkeypatch.setattr(background_role, "stop_holding_it", clear)
    monkeypatch.setattr(background_role, "run_due_syncs_once", nothing)
    monkeypatch.setattr(background_role, "_upgrade_repairs_once", nothing)
    return seen


async def _run_until(parts: frozenset[str], started: asyncio.Event) -> None:
    task = asyncio.create_task(background_role.run_worker_loops(parts))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_the_inbox_child_drains_and_never_touches_the_heartbeat(no_loops: dict[str, Any]) -> None:
    await _run_until(frozenset({background_role.INBOX}), no_loops["inbox"])
    assert not no_loops["ctem"].is_set()
    assert no_loops["said"] == 0
    assert no_loops["cleared"] == 0
    assert passes._tracks_signal_inbox is True


@pytest.mark.asyncio
async def test_a_side_inbox_child_drains_untracked_and_never_touches_the_heartbeat(no_loops: dict[str, Any]) -> None:
    await _run_until(frozenset({background_role.INBOX_SIDE}), no_loops["inbox"])
    assert not no_loops["ctem"].is_set()
    assert no_loops["said"] == 0
    assert no_loops["cleared"] == 0
    assert passes._tracks_signal_inbox is False


@pytest.mark.asyncio
async def test_an_untracked_drain_writes_no_pass_run_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import inbox_drain
    from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

    tracked: list[str] = []

    async def track(name: str, settings: dict[str, Any], work: Any) -> Any:
        tracked.append(name)
        return await work

    async def drain_within(deadline: float) -> dict[str, int]:
        return {"recorded": 3}

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(ctem_pass_runs, "track", track)
    monkeypatch.setattr(inbox_drain, "drain_within", drain_within)
    monkeypatch.setattr(ctem_signal_inbox, "refresh_dead_letter_gauge", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "note_settled", lambda drained: None)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "refresh_oldest_age", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "check_baseline", nothing)

    monkeypatch.setattr(passes, "_tracks_signal_inbox", False)
    assert await passes._drain_inbox(1.0) == {"recorded": 3}
    assert tracked == []
    monkeypatch.setattr(passes, "_tracks_signal_inbox", True)
    assert await passes._drain_inbox(1.0) == {"recorded": 3}
    assert tracked == ["signal_inbox"]


@pytest.mark.asyncio
async def test_the_passes_child_holds_the_heartbeat_and_leaves_the_inbox_alone(no_loops: dict[str, Any]) -> None:
    await _run_until(frozenset({background_role.PASSES}), no_loops["ctem"])
    assert not no_loops["inbox"].is_set()
    assert no_loops["said"] >= 1
    assert no_loops["cleared"] == 1
    # The cycle's own 'signal inbox' pass stands aside: the inbox children drain it.
    assert passes._inbox_elsewhere is True


@pytest.mark.asyncio
async def test_the_cycle_pass_stands_aside_while_siblings_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    drained: list[float] = []

    async def drain(deadline: float) -> dict[str, int]:
        drained.append(deadline)
        return {}

    monkeypatch.setattr(passes, "_drain_inbox", drain)
    monkeypatch.setattr(passes, "_drain_loop_running", False)
    monkeypatch.setattr(passes, "_inbox_elsewhere", True)
    await passes._signal_inbox(1.0)
    assert drained == []
    monkeypatch.setattr(passes, "_inbox_elsewhere", False)
    await passes._signal_inbox(1.0)
    assert drained == [1.0]


@pytest.mark.asyncio
async def test_supervise_all_starts_one_supervisor_per_planned_child(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[frozenset[str] | None] = []
    all_started = asyncio.Event()

    async def fake_supervise(*_args: Any, parts: frozenset[str] | None = None, **_kwargs: Any) -> None:
        started.append(parts)
        if len(started) == 3:
            all_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(bp, "supervise", fake_supervise)
    task = asyncio.create_task(bp.supervise_all(cpus=3))
    await asyncio.wait_for(all_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(sorted(p or ()) for p in started) == [["inbox"], ["inbox-side"], ["passes"]]


def test_the_worker_starts_the_split_supervisor() -> None:
    import inspect

    from app import worker

    assert "background_process.supervise_all()" in inspect.getsource(worker.startup)
