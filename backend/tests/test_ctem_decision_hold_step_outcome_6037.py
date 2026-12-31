"""The outcome of a preparatory or approved step lifts the #4312 hold (#6037).

A person answers a ``ctem.remediation.decision`` gate with a preparatory option ("create and price the
OpenCRQ scenario first") or approves a step the loop then applies. The loop records the outcome (a risk
priced at a new scenario or stage, a change applied through a bound integration) and files the
follow-up decision. Those events were not fact changes, so ``held_decision`` refused the re-file and the
stall sweep counted the answer as waiting on that person while the case waited on nobody.

- A risk record at a scenario and stage the case had no record for is a fact change; the same scenario
  recorded again at the same stage is not.
- An ``applied_change`` event is a fact change.
- A person's cancel, or a final answer, with no new fact still holds (no regression of #4312).
- The stall SQL reads the same rule, and a case whose follow-up decision is open waits on its person.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.cases import change_record, risk_facts

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch the devices of the finance team",
        remediation_kind="patch",
        keys=["patch:vulnerability/cve-2026-60371"],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW - timedelta(days=1),
        trigger_path="new_vulnerability",
        risk_scenario_ids=[],
        severity="P1",
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
    )


def _event(case: CtemCase, kind: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind=kind, at=at, **kw)


class _HeldSession:
    """Answers the held-decision read with the newest finished remediation decision."""

    def __init__(self, row: tuple[str, datetime] | None) -> None:
        self.row = row

    async def execute(self, _statement: object) -> SimpleNamespace:
        return SimpleNamespace(first=lambda: self.row)


class _RecordingSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)


def _risk_event(case: CtemCase, scenario: str, stage: str, at: datetime) -> CtemCaseEvent:
    """The event ``record_risk`` writes, read back from the function itself."""
    db = _RecordingSession()
    risk = {
        "stage": stage,
        "scenario_id": scenario,
        "currency": "EUR",
        "expected_loss_before": 120000,
        "sources": {"expected_loss_before": "scenario run 42"},
    }
    change_record.record_risk(cast("AsyncSession", db), case, risk, now=at)
    event = cast("CtemCaseEvent", db.added[0])
    assert event.kind == risk_facts.RISK_FACT_KIND
    return event


def _history(case: CtemCase) -> list[CtemCaseEvent]:
    return [
        _event(case, "signal", NOW - timedelta(days=2)),
        _event(case, "issue_added", NOW - timedelta(days=2)),
        _event(case, "gate", NOW - timedelta(hours=4)),
    ]


@pytest.mark.asyncio
async def test_a_preparatory_answer_then_a_priced_risk_lets_the_follow_up_decision_pass() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    answered_at = NOW - timedelta(hours=3)
    db = cast("AsyncSession", _HeldSession(("done", answered_at)))
    # The answer holds while the loop has not recorded the step's outcome.
    held = await risk_facts.held_decision(db, case, key, _history(case))
    assert held is not None and held[:2] == ("done", answered_at)
    # The loop creates and prices the scenario the answer asked for: the follow-up decision passes.
    priced = [*_history(case), _risk_event(case, "scenario-finance-devices", "priced", NOW - timedelta(hours=1))]
    assert risk_facts.last_fact_change(priced) == NOW - timedelta(hours=1)
    assert await risk_facts.held_decision(db, case, key, priced) is None


@pytest.mark.asyncio
async def test_a_risk_at_a_new_stage_of_a_known_scenario_is_a_fact_change() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    answered_at = NOW - timedelta(hours=3)
    db = cast("AsyncSession", _HeldSession(("done", answered_at)))
    before = [*_history(case), _risk_event(case, "scenario-a", "priced", NOW - timedelta(days=1))]
    held = await risk_facts.held_decision(db, case, key, before)
    assert held is not None and held[:2] == ("done", answered_at)
    planned = [*before, _risk_event(case, "scenario-a", "planned", NOW - timedelta(hours=1))]
    assert await risk_facts.held_decision(db, case, key, planned) is None


@pytest.mark.asyncio
async def test_an_approved_step_applied_lets_the_next_step_decision_pass() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    answered_at = NOW - timedelta(hours=3)
    db = cast("AsyncSession", _HeldSession(("done", answered_at)))
    applied = [
        *_history(case),
        _event(
            case,
            "applied_change",
            NOW - timedelta(hours=1),
            from_value="intune",
            to_value="setting",
            evidence=json.dumps({"ids": ["policy-1"], "rollback": "remove policy-1"}),
        ),
    ]
    assert await risk_facts.held_decision(db, case, key, applied) is None


@pytest.mark.asyncio
async def test_a_cancel_or_final_answer_with_no_new_fact_still_holds() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    for status in ("cancelled", "done"):
        finished = NOW - timedelta(hours=1)
        db = cast("AsyncSession", _HeldSession((status, finished)))
        # A risk already on the case before the answer, recorded again after it at the same scenario and
        # stage, and notes or gates: nothing about the case changed, the answer holds (#4312).
        quiet = [
            *_history(case),
            _risk_event(case, "scenario-a", "priced", NOW - timedelta(days=1)),
            _risk_event(case, "scenario-a", "priced", NOW - timedelta(minutes=30)),
            _event(case, "note", NOW - timedelta(minutes=20)),
            _event(case, "gate", NOW - timedelta(minutes=10)),
        ]
        held = await risk_facts.held_decision(db, case, key, quiet)
        assert held is not None and held[:2] == (status, finished)


def _compiled(clause: object) -> str:
    from sqlalchemy.dialects import postgresql

    return str(
        clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})  # type: ignore[attr-defined]
    )


def test_the_stall_sweep_reads_the_same_fact_change_rule() -> None:
    from sqlalchemy import String
    from sqlalchemy import cast as sql_cast

    sql = _compiled(stall._cancel_holds(sql_cast(CtemCase.id, String)))
    assert "ctem_case_events.at >= work_items.completed_at" in sql
    assert "'applied_change'" in sql
    # A risk event counts only when no earlier record of the case has its scenario and stage.
    assert "'risk'" in sql
    assert "ctem_case_events_1.from_value = ctem_case_events.from_value" in sql
    assert "ctem_case_events_1.to_value = ctem_case_events.to_value" in sql
    assert "ctem_case_events_1.at < ctem_case_events.at" in sql


def test_a_case_whose_follow_up_decision_is_open_waits_on_its_person() -> None:
    from sqlalchemy import String
    from sqlalchemy import cast as sql_cast

    sql = _compiled(stall._waits_on_someone(sql_cast(CtemCase.id, String)))
    # An open needs_human ctem: item of the case (the follow-up decision) keeps the case out of the stall raise.
    assert "work_items.needs_human IS true" in sql
    assert "work_items.correlation_key LIKE" in sql
    assert "work_items.status NOT IN" in sql
