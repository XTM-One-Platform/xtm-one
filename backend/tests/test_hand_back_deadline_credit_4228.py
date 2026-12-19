# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A run handed back by stopping workers (#4228, follow-up of #3378).

* each hand-back gives the deadline back what the stop cost it, once, capped at one more budget;
* a resumed run cut by the deadline after it worked fails as lost to restarts and is queued once more;
* ``run.failed`` says the resumes and the partial work of any failed run;
* a hand-back nobody resumed after it worked is queued once more too.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import assignment_run_resume as resume
from app.services import handed_back_sweep as sweep
from app.services import orchestration_engine as engine
from app.services import orchestration_reconciler as reconciler
from app.services import platform_events as pe
from app.services.background_checkpoint import COMPLETED_CALLS_KEY, HANDED_BACK_KEY, RESUMES_KEY
from app.services.orchestration_adapters import sub_agent as adapter

BUDGET = 1500.0


def _row(start: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="running",
        lease_owner="worker-b",
        deadline_at=start + timedelta(seconds=BUDGET),
        updated_at=start,
        payload={engine.START_BUDGET_PAYLOAD_KEY: BUDGET, engine.STARTED_AT_PAYLOAD_KEY: start.isoformat()},
    )


def _ctx(monkeypatch, row: SimpleNamespace) -> SimpleNamespace:
    async def locked(_db, _execution_id, **_kwargs):
        return row

    async def flush():
        return None

    async def commit():
        return None

    monkeypatch.setattr(engine, "_locked_get", locked)
    return SimpleNamespace(db=SimpleNamespace(flush=flush, commit=commit), worker_id="worker-b")


def _hand_back(monkeypatch, row: SimpleNamespace, stopped: datetime, handed: datetime) -> None:
    """The deferral of a hand-back at *handed*, its worker asked to stop at *stopped*."""
    import time

    # One frozen monotonic reading for the test and the adapter: a second live read inside
    # ``hand_back_stop_record`` would add the wall time between the two to the stop's cost.
    frozen = time.monotonic()
    asked = frozen - (handed - stopped).total_seconds()
    monkeypatch.setattr(reconciler, "stop_asked_at", lambda: asked)
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: frozen)
        record = adapter.hand_back_stop_record(row.deadline_at, now=handed)
    row.payload = {**row.payload, **record}
    # ``orchestration_engine.defer``: the deadline keeps what was left at the hand-back, from now.
    left = (row.deadline_at - handed).total_seconds()
    row.deadline_at = handed + timedelta(seconds=left)


def test_three_hand_backs_give_the_deadline_back_what_each_stop_cost(monkeypatch):
    start = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    row = _row(start)
    ctx = _ctx(monkeypatch, row)
    credited = []
    for at, wind_down, gap in ((300, 20, 95), (780, 30, 160), (1320, 25, 120)):
        stopped = start + timedelta(seconds=at)
        handed = stopped + timedelta(seconds=wind_down)
        left_at_stop = row.deadline_at - stopped
        _hand_back(monkeypatch, row, stopped, handed)
        claim = handed + timedelta(seconds=gap)
        lost, given = asyncio.run(adapter._give_hand_back_gap_back(ctx, row, now=claim))
        assert lost == pytest.approx(wind_down + gap)
        assert given == pytest.approx(wind_down + gap)
        credited.append(given)
        # The run resumes with the time it had when its worker was asked to stop.
        assert row.deadline_at == claim + left_at_stop
    assert row.deadline_at == start + timedelta(seconds=BUDGET + sum(credited))
    context: dict = {}
    for given in credited:
        context = resume.with_resume_credit(context, lost=given, given=given)
    assert context[resume.RESUME_CREDIT_KEY]["count"] == 3


def test_a_stop_is_credited_once_and_never_past_one_more_budget(monkeypatch):
    start = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    row = _row(start)
    ctx = _ctx(monkeypatch, row)
    stopped = start + timedelta(seconds=300)
    _hand_back(monkeypatch, row, stopped, stopped + timedelta(seconds=10))
    claim = stopped + timedelta(hours=3)
    _lost, given = asyncio.run(adapter._give_hand_back_gap_back(ctx, row, now=claim))
    assert row.deadline_at == start + timedelta(seconds=2 * BUDGET)
    assert given > 0
    # The record is cleared with the credit: the same stop is never credited again.
    assert row.payload.get(adapter.HAND_BACK_STOP_PAYLOAD_KEY) is None
    assert asyncio.run(adapter._give_hand_back_gap_back(ctx, row, now=claim)) == (0.0, 0.0)


def test_a_run_that_never_stopped_is_not_credited(monkeypatch):
    start = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    row = _row(start)
    ctx = _ctx(monkeypatch, row)
    before = row.deadline_at
    assert asyncio.run(adapter._give_hand_back_gap_back(ctx, row, now=start + timedelta(seconds=60))) == (0.0, 0.0)
    assert row.deadline_at == before
    assert adapter.hand_back_stop_record(None) == {}


def _resumed_context(*, calls: int = 21, resumes: int = 3) -> dict:
    return {
        "type": "schedule",
        RESUMES_KEY: [
            {"attempt": i + 1, "graceful": True, COMPLETED_CALLS_KEY: calls * (i + 1) // resumes}
            for i in range(resumes)
        ],
    }


def test_a_resumed_run_cut_after_output_fails_as_lost_to_restarts():
    from app.services.assignment_engine import (
        DeadlineCutTimeoutError,
        DeadlineLostToRestartsError,
        _loop_timeout_error,
    )

    deadline = datetime(2026, 12, 8, 6, 25, tzinfo=UTC)
    error = _loop_timeout_error(
        300.0, BUDGET, 301.0, 40, deadline_cut=True, trigger_context=_resumed_context(), deadline_at=deadline
    )
    assert isinstance(error, DeadlineLostToRestartsError)
    assert str(error).startswith(resume.DEADLINE_LOST_TO_RESTARTS)
    assert "3 resume(s)" in str(error)
    # A first attempt cut by its deadline keeps its own words.
    first = _loop_timeout_error(300.0, BUDGET, 301.0, 40, deadline_cut=True, trigger_context={}, deadline_at=deadline)
    assert type(first) is DeadlineCutTimeoutError
    # Not cut by the deadline: the run's own timeout, whatever its resumes.
    own = _loop_timeout_error(BUDGET, BUDGET, BUDGET + 1, 40, deadline_cut=False, trigger_context=_resumed_context())
    assert not isinstance(own, DeadlineCutTimeoutError)


def test_the_failed_event_says_the_resumes_of_any_failed_run():
    context = _resumed_context()
    data = pe.run_data(
        run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", prior_work=resume.prior_work(context)
    )
    assert data["resumes"] == 3 and data["completed_calls"] == 21 and data["partial"] is True
    assert data["lost_to_restarts"] is False
    never = pe.run_data(run_id=uuid.uuid4(), agent_id=uuid.uuid4(), reason="failed", prior_work=resume.prior_work({}))
    assert never["resumes"] == 0 and never["partial"] is False and never["completed_calls"] == 0


@pytest.mark.asyncio
async def test_a_hand_back_never_resumed_after_it_worked_is_queued_once_more(monkeypatch):
    from app.services import assignment_engine as ae

    queued: list = []

    async def _requeue(_db, _assignment, _agent, run):
        queued.append(run.id)
        return "fresh"

    async def _get(_model, key):
        return SimpleNamespace(id=key)

    monkeypatch.setattr(ae, "_requeue_after_restarts", _requeue)
    db = SimpleNamespace(get=_get)
    worked = SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        trigger_context={**_resumed_context(), HANDED_BACK_KEY: {"at": "2026-12-08T06:20:00+00:00", "attempt": 3}},
    )
    assert await sweep._requeue_if_it_worked(db, worked) == "fresh"
    idle = SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        trigger_context={HANDED_BACK_KEY: {"at": "2026-12-08T06:20:00+00:00", "attempt": 1}},
    )
    assert await sweep._requeue_if_it_worked(db, idle) is None
    assert queued == [worked.id]
