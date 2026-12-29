# SPDX-License-Identifier: Apache-2.0

"""#6110: a launch of approved injects says what it plays, and an agent untested count is reconciled.

Pinned without a database and without OpenAEV:
- a scoped gate with ``approved_inject_ids`` states the approved step count after the agent's subject and says the technique figures
  are the whole scenario's, never the launch's;
- an agent count of untested techniques (digits or words up to twenty) that differs from the scenario record
  is followed by the record's count, in the option effects and the context; an equal count is unchanged;
- a scoped gate with no approved set, a whole-scenario gate and an atomic gate keep their lines;
- every completion is idempotent.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.core import card_leads
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"

_ASK: dict[str, Any] = {
    "question": "Launch the five new test steps?",
    "context": "Five new steps were built for the case.",
    "options": [
        {"key": "A", "label": "Launch the five steps", "effect": "Runs the five approved steps on the case host."},
        {"key": "B", "label": "Do not launch", "effect": "Nothing runs. The seven techniques stay untested."},
    ],
    "recommendation": "A",
}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found() -> dict[str, Any]:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {
            "scenario_id": _SCENARIO_ID,
            "name": "APT emulation",
            "url": _URL,
            "techniques_total": 16,
            "techniques_playable": 14,
            "missing_techniques": ["T1566.002", "T1190"],
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None and scenario_mod.is_partial(found)
    return found


def _full(out: dict[str, Any]) -> str:
    return str(out.get("context_full") or out.get("context") or "")


def test_an_approved_inject_launch_names_its_steps_and_the_whole_scenario_figures() -> None:
    found = _found()
    out = scenario_mod.complete_ask(_ASK, found, None, "APT-X", scoped=True, approved=5)
    context = str(out["context"])
    subject, line = context.splitlines()[:2]
    assert subject == _ASK["context"]
    assert line.startswith(f"{card_leads.PARTIAL_LEAD} this launch plays the 5 approved steps only.")
    assert "Whole scenario, not this launch: 14 of 16 techniques are playable" in context
    assert "2 will not be tested by any launch" in context and "T1566.002" in context
    assert scenario_mod.PARTIAL_RUN not in context
    assert out["question"] == _ASK["question"] and out["recommendation"] == "A"
    assert [o["key"] for o in out["options"]] == ["A", "B"]
    # The agent's "seven" is kept, the scenario record's count said in a separate sentence after it (#6185).
    effect = out["options"][1]["effect"]
    assert (
        "The seven techniques stay untested. The scenario record counts 2 techniques untested by any launch." in effect
    )
    assert out["options"][0] == _ASK["options"][0]
    again = scenario_mod.complete_ask(out, found, None, "APT-X", scoped=True, approved=5)
    assert again == out


def test_one_approved_step_is_singular() -> None:
    assert "plays the 1 approved step only." in scenario_mod.scoped_partial_line(_found(), 1)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "The seven techniques stay untested.",
            "The seven techniques stay untested. The scenario record counts 2 techniques untested by any launch.",
        ),
        (
            "7 techniques will not be tested",
            "7 techniques will not be tested. The scenario record counts 2 techniques untested by any launch.",
        ),
        # #6185: technique counts only; a count of devices, assets or steps is never read.
        ("Twelve are not tested yet.", "Twelve are not tested yet."),
        ("The 3 offline devices stay untested", "The 3 offline devices stay untested"),
        ("Two techniques stay untested.", "Two techniques stay untested."),
        ("2 untested", "2 untested"),
        ("Runs 5 steps on 3 hosts.", "Runs 5 steps on 3 hosts."),
        ("14 of 16 techniques are playable; 2 will not be tested", "14 of 16 techniques are playable; 2 will not"),
    ],
)
def test_the_count_check_reads_digits_and_words(text: str, expected: str) -> None:
    out = scenario_mod.reconciled_count_text(text, 2)
    assert expected in out
    assert scenario_mod.reconciled_count_text(out, 2) == out


def test_the_agent_context_count_is_reconciled_too() -> None:
    ask = {**_ASK, "context": "After it, nine techniques stay untested."}
    out = scenario_mod.complete_ask(ask, _found(), None, "APT-X", scoped=True, approved=5)
    assert str(out["context"]).startswith("After it, nine techniques stay untested.")
    assert "The scenario record counts 2 techniques untested by any launch." in _full(out)


def test_a_device_count_is_unchanged_and_a_legacy_note_is_removed() -> None:
    # #6185 acceptance: the device count case is unchanged; the old mid-sentence note goes.
    assert scenario_mod.reconciled_count_text("The 3 offline devices stay untested", 1) == (
        "The 3 offline devices stay untested"
    )
    legacy = "The 3 (scenario record: 1 untested by any launch) offline devices stay untested."
    assert scenario_mod.reconciled_count_text(legacy, 1) == "The 3 offline devices stay untested."


def test_a_scoped_gate_with_no_approved_set_keeps_the_scenario_line() -> None:
    out = scenario_mod.complete_ask(_ASK, _found(), None, "APT-X", scoped=True)
    assert f"\n{card_leads.PARTIAL_LEAD} 14 of 16 techniques are playable" in str(out["context"])


def test_whole_scenario_and_atomic_gates_are_unchanged() -> None:
    found = _found()
    whole = scenario_mod.complete_ask(_ASK, found, None, "APT-X")
    assert whole == scenario_mod.complete_ask(_ASK, found, None, "APT-X", approved=5)
    assert "scenario record" not in str(whole)
    atomic = scenario_mod.complete_ask(_ASK, found, None, "APT-X", atomic=True, approved=5)
    assert atomic["context"] == _ASK["context"] and atomic["options"] == _ASK["options"]


async def test_the_gate_passes_the_approved_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_facts
    from app.services.ctem.scoping import case_history
    from app.services.ctem.validation import control_measurement as measurement

    seen: list[int] = []
    case = SimpleNamespace(id="c1", remediation_kind=None, validations=[])

    class _Gate:
        async def get(self, _model: object, _id: object) -> object:
            return case

    async def _events(_db: object, _ids: object) -> dict[str, list[object]]:
        return {"c1": []}

    def _record(ask: Any, found: Any, package: Any, threat: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["approved"])
        return dict(ask)

    found = {**_found(), "scenario_id": None}
    monkeypatch.setattr(measurement, "case_id_of", lambda _key: "c1")
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(scenario_mod, "gate_scenario", lambda _events, _payload: (found, found))
    monkeypatch.setattr(case_facts, "threat_package_of", lambda _events: None)
    monkeypatch.setattr(scenario_mod, "complete_ask", _record)
    for payload in ({"approved_inject_ids": ["a", "b", "c"]}, {"retest_ids": ["r"]}, None):
        await scenario_ask.complete_gate_ask(_Gate(), "ctem:validation:c1", _ASK, payload=payload)  # type: ignore[arg-type]
    assert seen == [3, 0, 0]
