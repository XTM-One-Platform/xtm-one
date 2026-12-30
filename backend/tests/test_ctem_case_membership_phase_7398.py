# SPDX-License-Identifier: Apache-2.0

"""A signal or a member joining, leaving or returning never moves a case's phase; a reopening does (#7398).

The phase says where the work of the case stands. ``position`` (the Cases list, the overview) and
the served history (the case page) answer the same phase, whether the events are read oldest or
newest first.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CLOSED_STATES
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
CASE = uuid.UUID(int=17)
PERSON = str(uuid.UUID(int=1))
MEMBERSHIP = ["signal", "issue_added", "issue_reopened", "issue_closed"]
GATE = "ctem.remediation.decision"


def _event(
    kind: str,
    minutes: int,
    *,
    from_value: str | None = None,
    to_value: str | None = None,
    reason: str | None = None,
) -> Any:
    """A stand-in for a stored case event."""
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


def _state(minutes: int, from_value: str, to_value: str) -> Any:
    return _event("state", minutes, from_value=from_value, to_value=to_value)


def _served(events: list[Any]) -> list[dict[str, Any]]:
    return audit.annotate([view_of._event(row, view_of.ViewerView()) for row in events], people=[PERSON])


def _phase(events: list[Any]) -> str | None:
    """The phase of *events*, once every reader, in both reading orders, answered the same one."""
    answers: set[str | None] = set()
    for given in (events, events[::-1]):
        served = _served(given)
        answers |= {
            audit.position(given, PERSON)["phase"],
            view_of.case_position(given, view_of.ViewerView(), PERSON)["phase"],
            audit.current_phase(served),
            audit.run_phase(NOW + timedelta(days=1), served),
        }
    assert len(answers) == 1, answers
    return answers.pop()


REACHED: dict[str, list[Any]] = {
    "prioritization": [_event("created", 0), _event("signal", 1), _event("exploitation", 5)],
    "validation": [_event("created", 0), _event("signal", 1), _event("validation", 30, to_value="planned")],
    "remediation": [
        _event("created", 0),
        _event("signal", 1),
        _event("exploitation", 5),
        _event("gate", 20, from_value=GATE, to_value="waited", reason=PERSON),
        _state(20, "analyzing", "waiting_decision"),
    ],
}


@pytest.mark.parametrize("kind", MEMBERSHIP)
@pytest.mark.parametrize("phase", sorted(REACHED))
def test_a_membership_event_never_moves_the_phase(kind: str, phase: str) -> None:
    assert _phase(REACHED[phase]) == phase
    assert _phase([*REACHED[phase], _event(kind, 60)]) == phase


@pytest.mark.parametrize("kind", MEMBERSHIP)
def test_the_case_still_names_its_open_gate(kind: str) -> None:
    events = [*REACHED["remediation"], _event(kind, 60)]
    waiting = audit.position(events, PERSON)["waiting_on"]
    assert waiting is not None
    assert waiting["gate"] == GATE
    assert waiting["by"] == PERSON


@pytest.mark.parametrize("kind", MEMBERSHIP)
def test_a_new_case_is_in_discovery(kind: str) -> None:
    assert _phase([_event("created", 0), _event("signal", 1), _event(kind, 2)]) == "discovery"
    # A history that opens on the member itself starts in discovery too.
    assert _phase([_event(kind, 0)]) == "discovery"


@pytest.mark.parametrize("closed", CLOSED_STATES)
@pytest.mark.parametrize(
    ("target", "phase"),
    [
        ("new", "discovery"),
        ("analyzing", "prioritization"),
        ("remediating", "remediation"),
        ("validating", "validation"),
    ],
)
def test_a_reopened_case_is_in_the_phase_of_its_new_state(closed: str, target: str, phase: str) -> None:
    events = [
        *REACHED["remediation"],
        _event("validation", 60, to_value="passed"),
        _state(60, "validating", closed),
        _event("issue_reopened", 90),
        _state(90, closed, target),
    ]
    assert _phase(events) == phase
    # A member that comes back after the reopening leaves it there.
    assert _phase([*events, _event("issue_reopened", 95)]) == phase


@pytest.mark.parametrize("closed", ["resolved", "mitigated_watching"])
@pytest.mark.parametrize(("target", "phase"), [("new", "discovery"), ("remediating", "remediation")])
def test_a_failed_re_test_reopens_in_either_reading_order(closed: str, target: str, phase: str) -> None:
    # The re-test and the reopening it causes are written at the same instant.
    events = [
        *REACHED["remediation"],
        _state(60, "validating", closed),
        _event("validation", 90, to_value="failed"),
        _state(90, closed, target),
    ]
    assert _phase(events) == phase
    for given in (events, events[::-1]):
        rows = {(e["kind"], e["to"]): e["phase"] for e in _served(given)}
        assert rows[("validation", "failed")] == "validation"
        assert rows[("state", target)] == phase


def test_a_state_move_of_an_open_case_still_carries_its_phase() -> None:
    assert _phase([*REACHED["prioritization"], _state(60, "analyzing", "remediating")]) == "prioritization"


def test_the_time_in_a_phase_is_not_cut_by_a_signal() -> None:
    events = [_event("created", 0), _event("exploitation", 5), _event("signal", 45)]
    summary = audit.phases(_served(events), now=NOW + timedelta(minutes=65))
    rows = {row["phase"]: row for row in summary["phases"]}
    assert rows["discovery"]["seconds"] == 5 * 60
    assert rows["prioritization"]["seconds"] == 60 * 60
    assert rows["prioritization"]["exited_at"] is None
    assert summary["current"] == "prioritization"


@pytest.mark.parametrize("phase", sorted(REACHED))
def test_a_case_closed_by_its_source_keeps_the_phase_it_had_reached(phase: str) -> None:
    events = [*REACHED[phase], _event("issue_closed", 60), _state(60, "remediating", "resolved")]
    assert _phase(events) == phase


def test_a_stall_at_the_instant_of_a_reopening_is_read_alike() -> None:
    stalled, reopened = _event("stalled", 90), _state(90, "resolved", "new")
    for tie in ([stalled, reopened], [reopened, stalled]):
        events = [_event("created", 0), *tie]
        served = [view_of._event(row, view_of.ViewerView()) for row in events]
        assert audit.position(events)["stalled_since"] == audit.stalled_since(served)
