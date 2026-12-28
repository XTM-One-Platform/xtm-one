# SPDX-License-Identifier: Apache-2.0

"""#7180: a hunt triage clears its rows on its counts alone, and what it holds of a decision is put back whole."""

from __future__ import annotations

from typing import Any

import pytest

from app.agents import opencti_pir_desk as desk
from app.services import ctem_hunt_triage as hunt_triage
from app.services import ctem_signals as signals

FULL = {"rows_total": 8, "rows_reviewed": 8, "rows_about_threat": 0}


@pytest.mark.parametrize("triage", [FULL, {k: str(v) for k, v in FULL.items()}, {**FULL, "verdict_scope": "full"}])
def test_every_row_reviewed_and_none_about_the_threat_clears(triage: dict[str, Any]) -> None:
    assert signals.triage_clears(triage, None)
    assert signals.triage_clears(triage, {"hit_count": 3, "row_count": 8})


@pytest.mark.parametrize(
    "triage",
    [
        None,
        {},
        {"verdict": "benign: none of the rows is about the threat", "rows_total": 8, "rows_reviewed": 8},
        {"rows_about_threat": 0},
        {**FULL, "rows_about_threat": 1},
        {**FULL, "rows_about_threat": False},
        {**FULL, "rows_about_threat": "none"},
        {**FULL, "rows_reviewed": 7},
        {**FULL, "rows_not_reviewed": 1},
        {**FULL, "verdict_scope": "Partial"},
    ],
)
def test_anything_less_clears_nothing(triage: Any) -> None:
    assert not signals.triage_clears(triage, None)


def test_a_triage_of_fewer_rows_than_the_hits_name_clears_nothing() -> None:
    assert not signals.triage_clears(FULL, {"rows_total": 12})


@pytest.mark.parametrize("state", [hunt_triage.CLEARED, hunt_triage.WAITING])
def test_what_is_held_is_put_back_whole(state: str) -> None:
    decision = {
        "outcome": "case",
        "severity": "P2",
        "sla_hours": 72,
        "scope": {"sources": [{"from": "asset", "name": "a"}], "risk_scenarios": [{"id": "s"}]},
        "reconcile": {"assets": ["a"]},
    }
    held = hunt_triage.hold(decision, state)
    assert hunt_triage.held_state(held) == state
    assert "severity" not in held and "sla_hours" not in held
    assert hunt_triage.hold(held, None) == decision
    # Holding twice, or moving from one state to the other, never loses the decision.
    other = hunt_triage.CLEARED if state == hunt_triage.WAITING else hunt_triage.WAITING
    assert hunt_triage.hold(hunt_triage.hold(held, other), None) == decision


def test_the_desk_triages_before_it_records_hits_unless_the_gate_waits() -> None:
    text = desk._HITS
    alone, waits = text.index("When the gate runs without approval"), text.index("When it waits")
    assert alone < text.index("triage a rule's rows yourself before you record any of them") < waits
    assert alone < text.index("Record the rule's hits signal after it") < waits
    assert waits < text.index("record the rule's hits signal first")
    assert "rows_about_threat, the number of rows about the hunted threat plus those you cannot explain" in text
    assert "that the case keeps its priority until these rows are triaged" in text
