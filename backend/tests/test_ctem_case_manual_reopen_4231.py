# SPDX-License-Identifier: Apache-2.0
"""A case reopened by ``update_case`` is a reopen for the loop (#4231).

A person (``PATCH /ctem/cases/{id}``, the bulk route) or an agent (``update_ctem_case``)
moving a closed case back into an open state goes through ``ctem_cases_store.update_case``:

* it queues one ``ctem_case.reopened`` (``case_data``, an event id stamped with the reopen),
  raised by the caller's ``publish_pending`` after its commit;
* the catch-up counts only the asks made since the last reopen: a case asked before its
  close (answered by a run, or asked ``MAX_ASKS`` times) is asked again, under a new event id;
* the automatic sweeps (``_gate_holds``) treat a reopened case with no decision filed since
  its reopen as gated: they propose the close instead of closing it.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_routing as routing
from app.services.ctem.cases import case_topics
from app.services.ctem.cases import cases_store as store
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_routing import _NOW, _OLD, LOOP, _case, _Db, _fleets, _loop
from tests.test_ctem_loop_close_cancels_work_3337 import NOW
from tests.test_ctem_loop_close_cancels_work_3337 import _case as _store_case
from tests.test_ctem_recompute_close_cancels_work_3560 import _Db as _StoreDb


def _reopened(events: pending_events.PendingEvents) -> list[tuple[dict[str, Any], str]]:
    return [(data, event_id) for name, data, event_id in events.items if name == case_topics.CASE_REOPENED]


# -- update_case queues ctem_case.reopened --------------------------------------


@pytest.mark.parametrize("closed", ["resolved", "accepted_risk", "mitigated_watching"])
@pytest.mark.parametrize("actor_kind", ["user", "agent"])
async def test_a_reopen_queues_one_reopened_event(closed: str, actor_kind: str) -> None:
    case = _store_case(state=closed, owner_user_id=uuid.uuid4())
    events = pending_events.PendingEvents()
    await store.update_case(
        _StoreDb(),  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind=actor_kind,
        state="analyzing",
        reason="closed by mistake",
        events=events,
        now=NOW,
    )
    ((data, event_id),) = _reopened(events)
    assert data["case_id"] == str(case.id)
    assert data["state"] == "analyzing"
    assert "resolution_kind" not in data
    assert event_id == case_topics.case_event_id(case_topics.CASE_REOPENED, case, NOW.isoformat())
    assert case.resolution_kind is None


async def test_each_reopen_has_its_own_event_id_and_a_replay_the_same() -> None:
    case = _store_case(state="resolved", owner_user_id=uuid.uuid4())
    ids = []
    for at in (NOW, NOW, NOW + timedelta(hours=1)):
        case.state = "resolved"
        events = pending_events.PendingEvents()
        await store.update_case(
            _StoreDb(),  # type: ignore[arg-type]
            case,
            actor="someone",
            actor_kind="user",
            state="analyzing",
            reason="closed by mistake",
            events=events,
            now=at,
        )
        ((_data, event_id),) = _reopened(events)
        ids.append(event_id)
    assert ids[0] == ids[1] != ids[2]


async def test_a_move_between_open_states_or_a_close_raises_no_reopen() -> None:
    case = _store_case(state="analyzing", owner_user_id=uuid.uuid4())
    events = pending_events.PendingEvents()
    await store.update_case(
        _StoreDb(),  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind="user",
        state="remediating",
        events=events,
        now=NOW,
    )
    assert _reopened(events) == []


async def test_without_events_the_reopen_is_still_written() -> None:
    case = _store_case(state="resolved", owner_user_id=uuid.uuid4())
    await store.update_case(
        _StoreDb(),  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind="user",
        state="analyzing",
        reason="closed by mistake",
        now=NOW,
    )
    assert case.state == "analyzing"


# -- the catch-up starts a fresh ask budget at a reopen -------------------------


def _reopen(case: Any, at: Any) -> tuple[Any, ...]:
    return (case.id, "analyzing", at, "state")


async def test_a_case_asked_and_run_before_its_close_is_asked_again_after_its_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Asked at _OLD - 2h, answered by a run at _OLD - 1h, closed then reopened at _OLD.
    _fleets(monkeypatch, [_loop()])
    x = _case("P1", 1)
    asked = [(x.id, LOOP, _OLD - timedelta(hours=2)), _reopen(x, _OLD)]
    db = _Db([x], asked=asked, open_keys=[], runs=[(str(x.id), _OLD - timedelta(hours=1))])
    # The ask number counts the ask before the reopen: a new event id, never the first ask's.
    assert await routing.plan_catch_up_asks(db, now=_NOW) == [(x, LOOP, 1)]  # type: ignore[arg-type]


async def test_a_run_after_the_reopen_answers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleets(monkeypatch, [_loop()])
    x = _case("P1", 1)
    asked = [(x.id, LOOP, _OLD - timedelta(hours=2)), _reopen(x, _OLD)]
    db = _Db([x], asked=asked, open_keys=[], runs=[(str(x.id), _OLD + timedelta(seconds=30))])
    assert await routing.plan_catch_up_asks(db, now=_NOW) == []  # type: ignore[arg-type]


async def test_a_case_at_max_asks_before_its_close_is_asked_again_after_its_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fleets(monkeypatch, [_loop()])
    x = _case("P1", 1)
    before = [(x.id, LOOP, _OLD - timedelta(hours=3 + i)) for i in range(routing.MAX_ASKS)]
    db = _Db([x], asked=[*before, _reopen(x, _OLD)], open_keys=[])
    assert await routing.plan_catch_up_asks(db, now=_NOW) == [(x, LOOP, routing.MAX_ASKS)]  # type: ignore[arg-type]
    assert await routing.asks_spent(_Db([x], asked=[*before, _reopen(x, _OLD)], open_keys=[]), [x.id]) == set()  # type: ignore[arg-type]


async def test_asks_after_the_reopen_count_against_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleets(monkeypatch, [_loop()])
    x = _case("P1", 1)
    after = [(x.id, LOOP, _OLD + timedelta(seconds=i + 1)) for i in range(routing.MAX_ASKS)]
    asked = [(x.id, LOOP, _OLD - timedelta(hours=5)), _reopen(x, _OLD), *after]
    assert await routing.plan_catch_up_asks(_Db([x], asked=asked, open_keys=[]), now=_NOW) == []  # type: ignore[arg-type]
    assert await routing.asks_spent(_Db([x], asked=asked, open_keys=[]), [x.id]) == {str(x.id)}  # type: ignore[arg-type]


def test_the_ask_history_folds_reopens_and_asks() -> None:
    cid = uuid.uuid4()
    rows = [
        (cid, LOOP, _OLD - timedelta(hours=1), routing.OWNER_REQUESTED),
        (cid, "analyzing", _OLD, "state"),
        (cid, LOOP, _OLD + timedelta(minutes=1), routing.OWNER_REQUESTED),
    ]
    history = routing._ask_history(rows)
    asked = history.owners[(str(cid), LOOP)]
    assert (asked.total, asked.count, asked.last) == (2, 1, _OLD + timedelta(minutes=1))
    assert history.reopened == {str(cid): _OLD}


def test_the_ask_query_reads_the_reopens() -> None:
    from sqlalchemy.dialects import postgresql

    sql = str(
        routing._ask_history_query([uuid.uuid4()]).compile(
            dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "owner_requested" in sql and "'state'" in sql and "'resolved'" in sql and "'analyzing'" in sql


# -- the sweeps' gate holds a reopened case with no decision since ---------------


class _GateDb:
    """Answers ``_open_gate`` (no open item), then the last reopen, then a decision filed since."""

    def __init__(self, reopened: Any, filed: bool) -> None:
        self.answers = [None, reopened, (uuid.uuid4(),) if filed else None]

    async def execute(self, _statement: Any) -> Any:
        value = self.answers.pop(0)

        class _Res:
            def first(self) -> Any:
                return value

            def scalar(self) -> Any:
                return value

        return _Res()


async def _waits(_db: Any, _case: Any) -> bool:
    return True


@pytest.mark.parametrize(
    ("reopened", "filed", "holds"),
    [(None, False, False), (_OLD, False, True), (_OLD, True, False)],
)
async def test_a_reopened_case_with_no_decision_since_holds_its_close(
    monkeypatch: pytest.MonkeyPatch, reopened: Any, filed: bool, holds: bool
) -> None:
    monkeypatch.setattr(retire, "autonomy_waits", _waits)
    case = _store_case(state="analyzing")
    assert await retire._gate_holds(_GateDb(reopened, filed), case) is holds  # type: ignore[arg-type]
