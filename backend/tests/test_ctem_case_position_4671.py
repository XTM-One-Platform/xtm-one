# SPDX-License-Identifier: Apache-2.0

"""A case's position read in one pass from its event columns (#4671, umbrella #4152).

The Cases list and the overview computed each case's phase, wait and stall by annotating every
served event twice (a copy, its headline, its references): 0.10 to 0.14 s of the web loop a page
on ctem.one, and the whole history of every visible case for the overview. ``audit.position``
reads the same answer from the columns. Differential: on generated histories (ties on equal
dates, a gate asked twice, undated events, the kinds a viewer may be refused, every viewer) the
answer equals the composition it replaces. Deterministic: the guard counts calls, never time.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
PEOPLE = [str(uuid.UUID(int=n + 1)) for n in range(3)]
GATES = ["ctem.remediation.decision", "ctem.validation.non_readonly", "ctem.mobilize", "unknown.gate"]
KINDS = [
    "created",
    "signal",
    "state",
    "owner",
    "note",
    "gate",
    "stalled",
    "issue_added",
    "issue_closed",
    "issue_reopened",
    "ticket",
    "validation",
    "treatment_plan",
    "risk",
    "threat_package",
    "scenario",
    "loop_requested",
    "versions",
]
STATES = ["new", "triaged", "waiting_decision", "mitigated_watching", "remediating", "resolved"]
NOTES = [
    "Validation plan: run the check",
    "remediation started",
    "Triage done",
    "scoping of the assets",
    "nothing phased here",
    "",
    None,
]
VIEWS = [
    view_of.ViewerView(),
    view_of.ViewerView(opencti=True, opencrq=True, openaev=True),
    view_of.ViewerView(opencti=True),
]


def _row(rng: random.Random, case_id: uuid.UUID, base: datetime) -> SimpleNamespace:
    kind = rng.choice(KINDS)
    # Few distinct minutes: many events share a date, as a batch of writes does.
    at = None if rng.random() < 0.05 else base + timedelta(minutes=rng.randrange(12))
    from_value = to_value = reason = None
    if kind == "gate":
        from_value = rng.choice(GATES)
        to_value = rng.choice(["waited", "waited", "answered", "passed_automatically", "declined"])
        reason = rng.choice([*PEOPLE, "ctem-deciders", "", None])
    elif kind == "state":
        from_value, to_value = rng.choice(STATES), rng.choice(STATES)
        # A gate's own park, an evidence park and a hand move (#4839): the differential covers each.
        reason = rng.choice(
            ["by hand", None, f"waits on a person at gate {rng.choice(GATES)}", "waits on evidence: the asset list"]
        )
    elif kind == "note":
        reason = rng.choice(NOTES)
    elif kind in ("treatment_plan", "risk", "threat_package", "scenario", "ticket", "validation"):
        from_value, to_value, reason = "a", "b", "restricted words"
    elif kind == "created":
        to_value = rng.choice(["manual", "k"])
        reason = rng.choice(["signal 42", None])
    return SimpleNamespace(
        case_id=case_id,
        kind=kind,
        at=at,
        actor=rng.choice([*PEOPLE, "system", "agent-run", None]),
        from_value=from_value,
        to_value=to_value,
        reason=reason,
        issue=None,
        evidence=None,
    )


def _history(seed: int, size: int) -> list[SimpleNamespace]:
    rng = random.Random(seed)  # noqa: S311 (generated test data, seeded)
    case_id = uuid.uuid4()
    base = NOW - timedelta(days=rng.randrange(30))
    rows = [_row(rng, case_id, base) for _ in range(size)]
    # The store reads a history oldest first; equal dates keep the store's order.
    return sorted(rows, key=lambda r: r.at or datetime.min.replace(tzinfo=UTC))


def _reference(events: list[Any], view: view_of.ViewerView, owner: object) -> dict[str, Any]:
    """The composition ``case_position`` answered before #4671: served events, annotated."""
    served = [view_of._event(row, view) for row in events if row.kind != view_of.VERSIONS_KIND]
    return {
        "phase": audit.current_phase(served),
        "waiting_on": audit.open_wait(served, owner),
        "stalled_since": audit.stalled_since(served),
        # #4849: no generated history holds an evidence request, so no agent read is waited on.
        "evidence_read": None,
    }


@pytest.mark.parametrize("seed", range(400))
def test_the_one_pass_position_equals_the_served_composition(seed: int) -> None:
    events = _history(seed, size=1 + seed % 40)
    owner = PEOPLE[seed % len(PEOPLE)] if seed % 5 else None
    for view in VIEWS:
        assert view_of.case_position(events, view, owner) == _reference(events, view, owner)


def test_a_gate_asked_twice_before_its_answer_is_answered_once() -> None:
    case_id = uuid.uuid4()

    def gate(outcome: str, minutes: int) -> SimpleNamespace:
        return SimpleNamespace(
            case_id=case_id,
            kind="gate",
            at=NOW + timedelta(minutes=minutes),
            actor="agent",
            from_value="ctem.mobilize",
            to_value=outcome,
            reason=PEOPLE[0],
            issue=None,
            evidence=None,
        )

    events = [gate("waited", 0), gate("waited", 1), gate("answered", 2)]
    view = VIEWS[0]
    got = view_of.case_position(events, view, None)
    assert got == _reference(events, view, None)
    # One answer pairs both asks (#4839): nothing is left waiting.
    assert got["waiting_on"] is None


def test_an_empty_history_has_no_position() -> None:
    assert view_of.case_position([], VIEWS[0], PEOPLE[0]) == {
        "phase": None,
        "waiting_on": None,
        "stalled_since": None,
        "evidence_read": None,
    }


def test_a_note_cut_to_the_read_length_keeps_its_phase() -> None:
    # The store reads a note's first POSITION_NOTE_CHARS characters: its opening words name its phase.
    from app.services.ctem.cases import cases_store as store

    body = "Validation plan: " + "x" * 5000
    assert audit.note_phase(body[: store.POSITION_NOTE_CHARS]) == audit.note_phase(body)


def test_the_list_position_annotates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression guard at the production size (960 cases, ~20 events each): no annotate per row."""
    calls = {"annotate": 0, "headline": 0}
    real_annotate, real_headline = audit.annotate, audit.headline

    def _annotate(*args: Any, **kwargs: Any) -> Any:
        calls["annotate"] += 1
        return real_annotate(*args, **kwargs)

    def _headline(*args: Any, **kwargs: Any) -> Any:
        calls["headline"] += 1
        return real_headline(*args, **kwargs)

    monkeypatch.setattr(audit, "annotate", _annotate)
    monkeypatch.setattr(audit, "headline", _headline)
    histories = [_history(seed, size=20) for seed in range(960)]
    for events in histories:
        view_of.case_position(events, VIEWS[1], PEOPLE[0])
    assert calls == {"annotate": 0, "headline": 0}
