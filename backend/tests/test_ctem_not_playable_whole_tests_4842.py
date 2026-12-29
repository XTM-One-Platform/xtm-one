# SPDX-License-Identifier: Apache-2.0

"""#4842: the playable tests of a scenario are stored whole, and the not-playable line names whole tests,
then "and K more", with the threat package in its own sentence."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.services.ctem.validation import validation_scenario as scenario_mod

SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
URL = f"https://aev.example.com/admin/scenarios/{SCENARIO_ID}"
SEVEN = [
    "Phishing attachment download to temp (cleanup)",
    "batch file started through Windows Management Instrumentation (no cleanup)",
    "cabinet archive (partial cleanup)",
    "one-shot scheduled task (cleanup)",
    "one HTTPS request to the command and control server (no cleanup)",
    "registry run key persistence (cleanup)",
    "local account discovery through net user (no cleanup)",
]


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        row.at = row.at or datetime.now(UTC)
        self.added.append(row)


def _found(playable_tests: object, playable: int = 7) -> tuple[dict[str, Any], Any]:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4(), title="Phishing intrusion")
    data = {
        "scenario_id": SCENARIO_ID,
        "name": "Phishing emulation",
        "url": URL,
        "techniques_total": 18,
        "techniques_playable": playable,
        "playable_tests": playable_tests,
    }
    scenario_mod.record_scenario(db, case, data, actor="agent")  # type: ignore[arg-type]
    [row] = db.added
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found, row


def test_seven_tests_over_200_characters_are_stored_whole() -> None:
    text = "; ".join(SEVEN)
    assert len(text) > 200
    for given in (text, SEVEN):
        found, row = _found(given)
        # The case API keeps every test, and the history event carries every one of them.
        assert found["playable_tests"] == text
        assert found["name"] == "Phishing emulation"
        assert all(item in str(row.reason) for item in SEVEN)
        # The ``from`` column (300 characters) keeps only whole tests.
        assert len(row.from_value) <= 300
        stored = row.from_value.split("|", 1)[1].split("; ")
        assert stored and all(item in SEVEN for item in stored)


def test_the_card_line_ends_on_a_whole_test_or_and_k_more() -> None:
    found, _ = _found("; ".join(SEVEN))
    line = scenario_mod.not_playable_line(found, "CTEM threat package: phishing kit")
    first = line.split(". ", 1)[0]
    assert first.startswith(
        "Scenario not playable: 11 of 18 techniques have no payload; the playable injects run 7 tests: "
    )
    assert first.endswith(" more"), line
    named = first.split("tests: ", 1)[1].rsplit(" and ", 1)[0].split(", ")
    assert named and all(item in SEVEN for item in named)
    assert first.endswith(f"and {len(SEVEN) - len(named)} more")
    assert "one HT," not in line and ", not " not in line


def test_the_threat_package_stands_in_its_own_sentence() -> None:
    # #4817: only a scenario with no playable technique gets the not-playable card.
    found, _ = _found("; ".join(SEVEN[:2]), playable=0)
    line = scenario_mod.not_playable_line(found, "Phishing kit")
    assert line.endswith(f"run 2 tests: {SEVEN[0]} and {SEVEN[1]}. None of them tests the threat package Phishing kit.")
    out = scenario_mod.complete_ask(
        {"question": "Launch?", "context": "The scenario emulates the kit.", "options": [], "recommendation": None},
        found,
        {"name": "Phishing kit", "url": "https://cti.example.com/x"},
        "Phishing kit",
    )
    assert "None of them tests the threat package Phishing kit." in str(out["context"])


def test_an_older_event_in_the_figures_form_is_still_read() -> None:
    row = SimpleNamespace(
        kind="scenario",
        at=datetime.now(UTC),
        to_value=SCENARIO_ID,
        reason="Old emulation",
        evidence=URL,
        from_value="1/12|a DNS beacon",
    )
    found = scenario_mod.scenario_of([row])
    assert found is not None
    assert found["name"] == "Old emulation" and found["playable_tests"] == "a DNS beacon"
    assert found["techniques_missing"] == 11
