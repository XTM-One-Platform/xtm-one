"""A scheduled run whose attempt the engine took away is a restart, never a stop (#4688).

On a worker that is not draining, a lost lease or a newer attempt fires the
attempt's cancel event: the turn is cut, but nobody stopped the run. It is
handed back and resumed from its checkpoint, never settled ``interrupted``
with its item blocked. Only a real stop (an emergency stop, a cancel by a
person, a deletion), which writes ``cancelled``, is settled as one.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services import assignment_run_resume
from app.services import scheduled_work_item_runner as runner
from app.services import scheduled_work_items as swi


class TestWhoCutTheTurn:
    @pytest.mark.parametrize(
        ("run_status", "execution_state"),
        [
            ("running", "running"),
            ("running", "pending"),
            ("running", None),
            ("failed", "failed"),
            ("pending", "dead_letter"),
        ],
    )
    def test_a_taken_away_attempt_is_a_restart(self, run_status, execution_state):
        assert runner.cancel_origin_of(run_status, execution_state) == runner.TAKEN_AWAY

    @pytest.mark.parametrize(
        ("run_status", "execution_state"),
        [("cancelled", "cancelled"), ("cancelled", "running"), ("running", "cancelled"), (None, None)],
    )
    def test_a_cancel_or_a_deletion_is_a_stop(self, run_status, execution_state):
        assert runner.cancel_origin_of(run_status, execution_state) == runner.STOPPED_FROM_OUTSIDE

    @pytest.mark.asyncio
    async def test_an_unreadable_origin_is_read_as_a_stop(self):
        assert await runner._cancel_origin("not-a-uuid") == runner.STOPPED_FROM_OUTSIDE


def _cut_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


async def _outcome(monkeypatch, *, origin: str, stop_reason: str | None, stopping: bool = False, event=None):
    handed: list[str] = []

    async def _origin(_run_id):
        return origin

    async def _hand_back(run_id, **_kwargs):
        handed.append(run_id)

    monkeypatch.setattr(runner, "_cancel_origin", _origin)
    monkeypatch.setattr(assignment_run_resume, "hand_back", _hand_back)
    executed = await runner._outcome_of_turn(
        "run-1",
        text="answer",
        attempt=1,
        place=(1, 0),
        checkpoint=object(),
        cancel_event=_cut_event() if event is None else event,
        loop_outcome={"stop_reason": stop_reason},
        error_out={},
        messages_out=[],
        stopping=stopping,
    )
    return executed, handed


class TestLeaseLossOnANonDrainingWorker:
    @pytest.mark.asyncio
    async def test_a_turn_cut_by_lease_loss_is_handed_back_not_blocked(self, monkeypatch):
        executed, handed = await _outcome(monkeypatch, origin=runner.TAKEN_AWAY, stop_reason="cancelled")
        assert executed.kind == runner.HANDED_BACK
        assert executed.code != swi.OUTCOME_INTERRUPTED
        assert handed == ["run-1"]

    @pytest.mark.asyncio
    async def test_a_turn_that_finished_while_taken_away_keeps_its_answer(self, monkeypatch):
        executed, handed = await _outcome(monkeypatch, origin=runner.TAKEN_AWAY, stop_reason="end_turn")
        assert executed.kind == "done" and executed.text == "answer"
        assert handed == []


class TestARealStopStillSettlesInterrupted:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop_reason", ["cancelled", "end_turn"])
    async def test_an_emergency_stop_or_a_cancel_is_interrupted(self, monkeypatch, stop_reason):
        executed, handed = await _outcome(monkeypatch, origin=runner.STOPPED_FROM_OUTSIDE, stop_reason=stop_reason)
        assert executed.kind == "blocked"
        assert executed.code == swi.OUTCOME_INTERRUPTED
        assert handed == []

    @pytest.mark.asyncio
    async def test_a_stopping_worker_still_hands_back(self, monkeypatch):
        executed, handed = await _outcome(
            monkeypatch, origin=runner.STOPPED_FROM_OUTSIDE, stop_reason="cancelled", stopping=True
        )
        assert executed.kind == runner.HANDED_BACK and handed == ["run-1"]

    @pytest.mark.asyncio
    async def test_no_signal_is_done(self, monkeypatch):
        executed, handed = await _outcome(
            monkeypatch, origin=runner.STOPPED_FROM_OUTSIDE, stop_reason="end_turn", event=asyncio.Event()
        )
        assert executed.kind == "done" and handed == []
