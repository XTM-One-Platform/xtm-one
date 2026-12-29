# SPDX-License-Identifier: Apache-2.0

"""A CTEM case's state and its open decision never disagree, and an overdue decision is flagged (#5115).

- A treatment plan or an applied change under an open gate never takes a case out of
  ``waiting_decision`` (the ticket path is #4974): the event is written, the gate's answer sets the
  next state.
- A remediation decision is filed with its deadline as ``due_at``, so the stale flag and the
  past-due reminder see it; ``pending_decisions`` says when a deadline passed.
- The upgrade repair moves back a case left in ``remediating`` by an automatic move while its
  decision was already open, and dates the open decisions from their ask deadline.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status as status
from app.services.ctem.cases import change_record
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.decisions import remediation_decision as rd
from app.services.ctem.repairs import gate_state_repair as repair

T0 = datetime(2026, 12, 11, 11, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 12, 4, 0, tzinfo=UTC)
AGENT = str(uuid.uuid4())
PLAN_ID = str(uuid.uuid4())


class _Recorder:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)

    def states(self) -> list[CtemCaseEvent]:
        return [r for r in self.rows if isinstance(r, CtemCaseEvent) and r.kind == "state"]


def _case(state: str) -> CtemCase:
    case = CtemCase()
    for key, value in {
        "id": uuid.uuid4(),
        "state": state,
        "state_since": T0,
        "tickets": [],
        "validations": [],
        "validation_plan": None,
        "accepted_reason": None,
        "accepted_until": None,
    }.items():
        setattr(case, key, value)
    return case


def _change() -> dict[str, Any]:
    return {
        "integration": "defender",
        "kind": "ioc_prevention",
        "pushed": "block 1.2.3.4",
        "ids": ["ind-1"],
        "rollback": "delete ind-1",
    }


# --- the write paths ---------------------------------------------------------------------------


def test_a_plan_under_an_open_gate_is_recorded_and_the_case_stays_waiting() -> None:
    case = _case("waiting_decision")
    db = _Recorder()
    change_record.record_treatment_plan(cast(Any, db), case, {"id": PLAN_ID, "name": "Patch"}, None, now=T0, gated=True)
    assert case.state == "waiting_decision"
    assert db.states() == []
    assert [r.kind for r in db.rows] == ["treatment_plan"]


def test_an_applied_change_under_an_open_gate_is_recorded_and_the_case_stays_waiting() -> None:
    case = _case("waiting_decision")
    db = _Recorder()
    change_record.record_applied_change(cast(Any, db), case, _change(), now=T0, gated=True)
    assert case.state == "waiting_decision"
    assert db.states() == []
    assert [r.kind for r in db.rows] == ["applied_change"]


@pytest.mark.parametrize("state", ["analyzing", "waiting_decision"])
def test_without_an_open_gate_a_plan_still_moves_the_case_to_remediating(state: str) -> None:
    case = _case(state)
    db = _Recorder()
    change_record.record_treatment_plan(
        cast(Any, db), case, {"id": PLAN_ID, "name": "Patch"}, None, now=T0, gated=False
    )
    assert case.state == "remediating"
    assert [(e.from_value, e.to_value, e.reason) for e in db.states()] == [
        (state, "remediating", "remediation decided")
    ]


def test_without_an_open_gate_an_applied_change_still_moves_the_case_to_remediating() -> None:
    case = _case("analyzing")
    db = _Recorder()
    change_record.record_applied_change(cast(Any, db), case, _change(), now=T0)
    assert case.state == "remediating"


def test_gated_only_holds_waiting_decision_back() -> None:
    case = _case("analyzing")
    moved = status.after_remediation_plan(case, T0, actor="system", evidence=None, gated=True)
    assert moved is not None and case.state == "remediating"


# --- the deadline --------------------------------------------------------------------------------


def test_a_remediation_decision_is_due_at_its_ask_deadline() -> None:
    deadline = NOW + timedelta(hours=24)
    assert rd.decision_due_at({"deadline": deadline.isoformat()}) == deadline
    assert rd.decision_due_at({"deadline": "2026-12-13T10:00:00Z"}) == datetime(2026, 12, 13, 10, tzinfo=UTC)
    assert rd.decision_due_at({}) is None
    assert rd.decision_due_at(None) is None


def test_a_decision_due_in_the_past_is_flagged_stale_by_the_platform_rule() -> None:
    from app.services.work_item import work_item_stale_reason

    item = SimpleNamespace(
        status="open",
        action_mode=None,
        blocked_on=None,
        blocked_on_refs=None,
        correlation_key=f"ctem:remediation:{uuid.uuid4()}",
        payload={},
        due_at=rd.decision_due_at({"deadline": "2026-12-03T10:38:00+00:00"}),
        claimed_by_run_id=None,
        not_before=None,
        last_activity_at=NOW,
        created_at=NOW,
    )
    assert work_item_stale_reason(cast(Any, item), NOW) == "past_due"


def test_deadline_passed_reads_text_and_datetimes() -> None:
    assert order.deadline_passed("2026-12-03T10:38:00Z", NOW) is True
    assert order.deadline_passed(NOW + timedelta(minutes=1), NOW) is False
    assert order.deadline_passed(None, NOW) is False
    assert order.deadline_passed("not a date", NOW) is False


async def test_pending_decisions_say_when_a_deadline_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_service

    case_id = str(uuid.uuid4())

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get("correlation_key_prefix") != "ctem:":
            return []
        return [
            {
                "id": "late",
                "correlation_key": f"ctem:remediation:{case_id}",
                "title": "Remediation",
                "needs_human": True,
                "ask": {"deadline": "2026-12-03T10:38:00+00:00"},
                "created_at": "2026-12-01T10:00:00",
            },
            {
                "id": "ahead",
                "correlation_key": f"ctem:evidence:{case_id}",
                "title": "Evidence",
                "needs_human": True,
                "due_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
                "created_at": "2026-12-02T10:00:00",
            },
        ]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    pending = await order.pending_decisions(case_id, user_id="u1")
    assert [(p["work_item_id"], p["overdue"]) for p in pending] == [("late", True), ("ahead", False)]


# --- the upgrade repair --------------------------------------------------------------------------


def _left(reason: str, at: datetime) -> SimpleNamespace:
    return SimpleNamespace(kind="state", at=at, from_value="waiting_decision", to_value="remediating", reason=reason)


def _decision(case_id: Any, created: datetime, gate: str = "remediation") -> SimpleNamespace:
    return SimpleNamespace(correlation_key=f"ctem:{gate}:{case_id}", created_at=created)


def test_a_case_left_on_a_ticket_while_its_decision_was_open_goes_back_to_waiting() -> None:
    case_id = uuid.uuid4()
    events = [
        SimpleNamespace(
            kind="state",
            at=T0 - timedelta(days=9),
            from_value="validating",
            to_value="remediating",
            reason="re-test failed: x",
        ),
        SimpleNamespace(
            kind="state",
            at=T0 - timedelta(days=8),
            from_value="remediating",
            to_value="waiting_decision",
            reason="waits",
        ),
        _left("remediation ticket in flight", T0),
    ]
    move = repair.plan(case_id, "remediating", events, [_decision(case_id, T0 - timedelta(days=8))], NOW)
    assert move is not None
    assert (move.from_state, move.at) == ("remediating", NOW)
    assert move.reason.startswith("state repaired: the remediation decision is still open")


@pytest.mark.parametrize("reason", sorted(repair.AUTOMATIC_REASONS))
def test_every_automatic_move_out_is_repaired(reason: str) -> None:
    case_id = uuid.uuid4()
    move = repair.plan(case_id, "remediating", [_left(reason, T0)], [_decision(case_id, T0 - timedelta(hours=1))], NOW)
    assert move is not None


def test_a_decision_filed_after_the_move_leaves_the_case_where_it_is() -> None:
    case_id = uuid.uuid4()
    assert (
        repair.plan(
            case_id,
            "remediating",
            [_left("remediation ticket in flight", T0)],
            [_decision(case_id, T0 + timedelta(hours=1))],
            NOW,
        )
        is None
    )


def test_a_move_by_a_person_or_the_gate_answer_is_never_undone() -> None:
    case_id = uuid.uuid4()
    decisions = [_decision(case_id, T0 - timedelta(hours=1))]
    assert repair.plan(case_id, "remediating", [_left("the person chose to patch", T0)], decisions, NOW) is None
    assert repair.plan(case_id, "validating", [_left("remediation ticket in flight", T0)], decisions, NOW) is None
    assert repair.plan(case_id, "remediating", [_left("remediation ticket in flight", T0)], [], NOW) is None


def test_only_the_newest_move_counts() -> None:
    case_id = uuid.uuid4()
    events = [
        _left("remediation ticket in flight", T0),
        SimpleNamespace(
            kind="state", at=T0 + timedelta(hours=2), from_value="remediating", to_value="remediating", reason="x"
        ),
    ]
    assert repair.plan(case_id, "remediating", events, [_decision(case_id, T0 - timedelta(hours=1))], NOW) is None


def test_the_due_date_comes_from_the_ask_deadline() -> None:
    assert repair.due_from_deadline({"deadline": "2026-12-03T10:38:00Z"}) == datetime(2026, 12, 3, 10, 38, tzinfo=UTC)
    assert repair.due_from_deadline({"deadline": ""}) is None
    assert repair.due_from_deadline(None) is None
    assert repair.gate_of_key("ctem:remediation:abc") == "remediation"
