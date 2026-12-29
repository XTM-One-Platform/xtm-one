"""A merge, a fold, a split or a new target never moves a case's phase (#5917).

``merge_cases`` writes one ``merge`` event per folded case on the survivor, dated when the merge
runs, so it is the survivor's newest event. These bookkeeping kinds carry the phase the case is in:
a survivor waiting on a remediation decision stays in remediation, and a case that truly is in
discovery stays in discovery.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
CASE = uuid.UUID(int=17)
OTHER = str(uuid.UUID(int=18))
PERSON = str(uuid.UUID(int=1))
BOOKKEEPING = ["merge", "merged", "split", "retargeted"]


def _event(kind: str, minutes: int, *, from_value: str | None = None, to_value: str | None = None, reason: Any = None):
    return SimpleNamespace(
        case_id=CASE,
        kind=kind,
        at=NOW + timedelta(minutes=minutes),
        actor="system",
        from_value=from_value,
        to_value=to_value,
        reason=reason,
        issue=None,
        evidence=None,
    )


def _bookkeeping(kind: str, minutes: int) -> SimpleNamespace:
    if kind == "retargeted":
        return _event(kind, minutes, to_value="device:laptop-b")
    return _event(kind, minutes, from_value=OTHER, to_value=str(CASE))


def _served(events: list[Any]) -> list[dict[str, Any]]:
    return audit.annotate([view_of._event(row, view_of.ViewerView()) for row in events], people=[PERSON])


def _waiting_on_a_remediation_decision() -> list[SimpleNamespace]:
    return [
        _event("created", 0),
        _event("exploitation", 5),
        _event("state", 10, from_value="analyzing", to_value="remediating", reason="prioritized"),
        _event("gate", 20, from_value="ctem.remediation.decision", to_value="waited", reason=PERSON),
        _event("state", 21, from_value="remediating", to_value="waiting_decision", reason="waits on a person at gate"),
    ]


@pytest.mark.parametrize("kind", BOOKKEEPING)
def test_bookkeeping_kinds_carry_the_case_phase(kind: str) -> None:
    assert kind in audit.CARRY_KINDS
    assert kind not in audit.KIND_PHASE
    assert audit.own_phase({"kind": kind}) is None


@pytest.mark.parametrize("kind", BOOKKEEPING)
def test_a_survivor_waiting_on_a_remediation_decision_keeps_its_phase(kind: str) -> None:
    before = _waiting_on_a_remediation_decision()
    assert audit.position(before, PERSON)["phase"] == "remediation"
    events = [*before, _bookkeeping(kind, 60)]
    position = audit.position(events, PERSON)
    assert position["phase"] == "remediation"
    assert position["waiting_on"] is not None and position["waiting_on"]["gate"] == "ctem.remediation.decision"
    served = _served(events)
    assert audit.current_phase(served) == "remediation"
    assert served[-1]["phase"] == "remediation"


@pytest.mark.parametrize("kind", BOOKKEEPING)
def test_the_viewer_position_keeps_the_phase(kind: str) -> None:
    events = [*_waiting_on_a_remediation_decision(), _bookkeeping(kind, 60)]
    position = view_of.case_position(events, view_of.ViewerView(), PERSON, state="waiting_decision")
    assert position["phase"] == "remediation"


@pytest.mark.parametrize("kind", BOOKKEEPING)
def test_a_validation_survivor_keeps_its_phase(kind: str) -> None:
    events = [
        _event("created", 0),
        _event("validation", 30, from_value=None, to_value="planned"),
        _bookkeeping(kind, 60),
    ]
    assert audit.position(events, PERSON)["phase"] == "validation"
    assert audit.current_phase(_served(events)) == "validation"


@pytest.mark.parametrize("kind", BOOKKEEPING)
def test_a_case_in_discovery_stays_in_discovery(kind: str) -> None:
    events = [_event("created", 0), _event("signal", 1), _bookkeeping(kind, 60)]
    assert audit.position(events, PERSON)["phase"] == "discovery"
    assert audit.current_phase(_served(events)) == "discovery"
