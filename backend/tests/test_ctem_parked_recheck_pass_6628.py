# SPDX-License-Identifier: Apache-2.0
"""#6628: the parked recheck's own pass, the OpenCRQ read that outlives a pass, and the step of a cut sweep.

- a risk scenario read longer than one pass goes on in its own task and serves the next one, never started again;
- a failed, cut or partial read is never kept as an answer, and one slow reader never holds the others;
- a read reads its scenarios a few at a time and says when some did not answer;
- the pass gives way to the new signals, rests when nothing is owed, and one that decides nothing reads stalled;
- a sweep cancelled in the control fold or in a step names it, with the steps done.

The selection and the decisions run on PostgreSQL in ``test_ctem_parked_recheck_6628_postgres.py``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from app.integrations.providers.opencrq import risk_scenarios
from app.services.ctem.cases import duplicate_merge
from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from tests.opencrq_stub import stub_trpc
from tests.test_ctem_pass_deadlines_4063 import _Db, _Redis, _steps

FAST, SLOW = uuid.uuid4(), uuid.uuid4()


class _Session:
    """A session with the read cache of the real one (``info``)."""

    def __init__(self) -> None:
        self.info: dict[Any, Any] = {}

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


def _index(**kw: Any) -> gate.ScenarioIndex:
    return gate.ScenarioIndex(**{"connected": True, "note": "", **kw})


@pytest.fixture(autouse=True)
def _fresh_clocks() -> Iterator[None]:
    store._parked_rest[:] = [0.0, 0.0]
    store._parked_reached[0] = None
    yield
    store._parked_rest[:] = [0.0, 0.0]
    store._parked_reached[0] = None


@pytest.fixture
async def reads(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """``read_scenarios`` answering ``world['answers'][reader]`` once ``world['gates'][reader]`` is set."""
    from app.core import database

    world: dict[str, Any] = {"calls": [], "answers": {}, "gates": {}}

    async def read(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        world["calls"].append(user_id)
        if user_id in world["gates"]:
            await world["gates"][user_id].wait()
        return world["answers"].get(user_id) or _index()

    monkeypatch.setattr(store, "read_scenarios", read)
    monkeypatch.setattr(database, "async_session", _Session)
    yield world
    for task in store._SCENARIO_READS.values():
        task.cancel()
    store._SCENARIO_READS.clear()


async def _ask(reader: uuid.UUID, wait: float = 0.02) -> gate.ScenarioIndex:
    """One pass's read, in a session of its own."""
    return await store._bulk_scenarios(_Session(), reader, time.monotonic() + wait)  # type: ignore[arg-type]


async def test_a_read_longer_than_a_pass_is_finished_for_the_next_one(reads: dict[str, Any]) -> None:
    reads["gates"][SLOW] = asyncio.Event()
    with store.shared_reads({}):
        for _ in range(3):
            assert (await _ask(SLOW)).note == store.SCENARIOS_TIMED_OUT
        reads["gates"][SLOW].set()
        assert (await _ask(SLOW, 5.0)).connected
        assert not (await _ask(SLOW)).unanswered
    assert reads["calls"] == [SLOW]


async def test_one_slow_reader_never_holds_the_others(reads: dict[str, Any]) -> None:
    reads["gates"][SLOW] = asyncio.Event()
    with store.shared_reads({}):
        store.start_scenario_read(SLOW)
        store.start_scenario_read(FAST)
        assert (await _ask(FAST, 5.0)).connected
        assert (await _ask(SLOW)).note == store.SCENARIOS_TIMED_OUT


@pytest.mark.parametrize("connected", [False, True], ids=["failed", "partial"])
async def test_a_read_that_did_not_answer_is_asked_again(reads: dict[str, Any], connected: bool) -> None:
    reads["answers"][FAST] = _index(connected=connected, note="503", unanswered=True)
    with store.shared_reads({}):
        session = _Session()
        until = time.monotonic() + 5.0
        # Once in one pass, again in the next, and the answer kept once it comes.
        for _ in range(2):
            assert (await store._bulk_scenarios(session, FAST, until)).unanswered  # type: ignore[arg-type]
        assert len(reads["calls"]) == 1
        assert (await _ask(FAST, 5.0)).unanswered
        assert len(reads["calls"]) == 2
        reads["answers"][FAST] = _index()
        assert not (await _ask(FAST, 5.0)).unanswered
        assert not (await _ask(FAST, 5.0)).unanswered
        assert len(reads["calls"]) == 3


async def test_the_scenarios_are_read_a_few_at_a_time_and_a_partial_index_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    under_way = [0, 0]
    failing: dict[str, Any] = {}

    async def tenants(*_a: Any, **_k: Any) -> tuple[list[dict[str, str]], None]:
        return [{"id": "t", "name": "T"}], None

    async def trpc(_url: str, _headers: Any, name: str, *_a: Any, input: dict[str, Any], **_k: Any) -> tuple[Any, Any]:
        if name.endswith("Overview"):
            return [{"id": f"s{i}", "name": f"S{i}"} for i in range(12)], None
        under_way[0] += 1
        under_way[1] = max(under_way)
        await asyncio.sleep(0.001)
        under_way[0] -= 1
        ref = input["riskScenarioId"]
        return (None, failing[ref]) if ref in failing else ({"items": [{"supportingAssetId": f"a-{ref}"}]}, None)

    monkeypatch.setattr(risk_scenarios, "tenants", tenants)
    stub_trpc(monkeypatch, trpc)
    whole = await store._scenario_index("https://crq.test", {})
    assert whole.connected and not whole.unanswered and len(whole.by_asset_id) == 12
    assert under_way[1] == store.SCENARIO_CALLS_AT_ONCE
    failing["s3"] = "OpenCRQ returned no response"
    partial = await store._scenario_index("https://crq.test", {})
    assert partial.connected and partial.unanswered and "1 of 12" in partial.note
    assert len(partial.by_asset_id) == 11


async def test_the_pass_rests_when_nothing_is_owed_and_gives_way_to_the_new_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert store.parked_recheck_due()
    # A run that decided rows goes on at the next cycle.
    store._settle_parked_rest(3, reading=False)
    assert store.parked_recheck_due()
    # One that decided nothing waits longer each time, up to the rest; while a read is under way it does not grow.
    rests = []
    for _ in range(5):
        store._settle_parked_rest(0, reading=False)
        assert not store.parked_recheck_due()
        rests.append(round(store._parked_rest[0] - time.monotonic()))
    assert rests == [120, 240, 480, 600, 600]
    store._settle_parked_rest(0, reading=True)
    assert round(store._parked_rest[0] - time.monotonic()) == store.PARKED_RETRY_SECONDS
    monkeypatch.setattr(store, "new_backlog_high", lambda: True)
    store._settle_parked_rest(3, reading=False)
    assert not store.parked_recheck_due()


async def test_the_pass_does_not_run_before_it_is_due(monkeypatch: pytest.MonkeyPatch) -> None:
    async def must_not_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a resting pass reads nothing")

    store._rest_parked(60.0)
    monkeypatch.setattr(passes, "_paused", must_not_run)
    monkeypatch.setattr(ctem_pass_runs, "track", must_not_run)
    await passes._parked_recheck(time.monotonic() + 5)


def test_few_rows_are_selected_before_the_reach_is_known() -> None:
    first = store.parked_limit(store.RECHECK_BATCH)
    assert first == store.LOOKUP_RETRY_FIRST_CHUNKS * store.LOOKUP_RETRY_CHUNK < store.RECHECK_BATCH
    store._parked_reached[0] = 0
    assert store.parked_limit(store.RECHECK_BATCH) == 2 * store.LOOKUP_RETRY_CHUNK


async def test_a_pass_that_only_keeps_decisions_reads_stalled(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = {"outcome": {store.KEPT_DECISION: 2, store.SCENARIOS_UNANSWERED: 5}, "state": "completed", "started_at": "t"}
    runs = [dict(kept) for _ in range(ctem_pass_runs.STALL_RUNS)]

    async def history(_name: str, **_kw: Any) -> tuple[list[dict[str, Any]], bool]:
        return runs, False

    monkeypatch.setattr(pass_records, "history", history)
    assert "parked_recheck" in ctem_pass_runs.DECIDE_PASSES
    found = await ctem_pass_runs.stalled_passes(("parked_recheck",))
    assert found["parked_recheck"]["deferred"] == 7
    runs[-1]["outcome"] = {"to_validate": 1, store.KEPT_DECISION: 6}
    assert await ctem_pass_runs.stalled_passes(("parked_recheck",)) == {}


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


async def _cancelled(progress: dict[str, Any], seconds: float = 0.2) -> dict[str, Any]:
    run = case_sweep.sweep(
        _Db(),  # type: ignore[arg-type]
        events=pending_events.PendingEvents(),
        deadline=time.monotonic() + 60,
        progress=progress,
    )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run, timeout=seconds)
    return progress


async def test_a_cancelled_sweep_names_its_step_and_the_steps_done(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    from app.services.ctem.cases import case_drift_declared as drift

    async def stuck(*_a: Any, **_k: Any) -> int:
        await asyncio.sleep(60)
        return 0

    _steps(monkeypatch, [])
    monkeypatch.setattr(drift, "close_declared_drift_cases", stuck)
    progress = await _cancelled({"step": "catch-up", "steps_done": 0})
    assert progress == {"step": "declared", "steps_done": case_sweep.SWEEP_STEPS.index("declared")}


async def test_an_owners_step_that_never_ends_still_lets_every_other_step_run(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    from app.services.ctem.cases import case_owner as ctem_case_owner

    async def stuck(*_a: Any, **_k: Any) -> int:
        await asyncio.sleep(60)
        return 0

    _steps(monkeypatch, [])
    monkeypatch.setattr(ctem_case_owner, "backfill_owners", stuck)
    first = await _cancelled({})
    assert first == {"step": "owners", "steps_done": case_sweep.SWEEP_STEPS.index("owners")}
    # Cut inside it, the step runs last at the next sweep: the others are done before it, but the opening, which the
    # first sweep did (#7486).
    assert await _cancelled({}) == {"step": "owners", "steps_done": len(case_sweep.SWEEP_STEPS) - 2}


async def test_a_sweep_cancelled_in_the_control_fold_counts_no_step(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    async def stuck(*_a: Any, **_k: Any) -> int:
        await asyncio.sleep(60)
        return 0

    _steps(monkeypatch, [])
    monkeypatch.setattr(duplicate_merge, "merge_device_control_cases", stuck)
    progress = await _cancelled({"step": "catch-up", "steps_done": 0})
    assert progress == {"step": "control fold", "steps_done": 0}
