# SPDX-License-Identifier: Apache-2.0

"""#4817: a validation scenario stays playable when it is not fully completed.

Whenever at least one technique is playable, the gate keeps a launch of the playable part, names what it
will not test, offers the completion only while one can still add a payload, and never recommends the
cleanup by fallback. Only a scenario with no playable technique gets the not-playable card.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import decision_notes
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"

_LAUNCH_ASK: dict[str, Any] = {
    "question": "Launch the validation scenario?",
    "context": "16 of the 18 techniques can now be tested.",
    "options": [
        {"key": "groups", "label": "Launch on the target groups", "effect": "Runs the scenario on 2 groups."},
        {"key": "sample", "label": "Launch on the Windows sample", "effect": "Runs it on 3 assets."},
        {"key": "do_not_run", "label": "Do not run and clean up", "effect": "Delete the scenario."},
    ],
    "recommendation": "groups",
}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(raw: dict[str, Any]) -> dict[str, Any]:
    """The scenario as the case reads it back after :func:`record_scenario` wrote *raw*."""
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db), case, {"scenario_id": _SCENARIO_ID, "name": "APT emulation", "url": _URL, **raw}, actor="agent"
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found


def _labels(out: dict[str, Any]) -> list[str]:
    return [o["label"] for o in out["options"]]


def _recommended(out: dict[str, Any]) -> dict[str, Any]:
    return next(o for o in out["options"] if o["key"] == out["recommendation"])


def test_platform_incompatible_techniques_do_not_count_against_playability() -> None:
    found = _found(
        {
            "techniques_total": 18,
            "techniques_playable": 16,
            "incompatible_techniques": ["T1059.004", "T1543.002"],
            "incompatible_reason": "Linux-only",
            "completion_ran": True,
        }
    )
    assert found["playable"] is True
    assert found["techniques_incompatible"] == 2 and found["techniques_missing_emulable"] == 0
    assert found["incompatible_ids"] == ["T1059.004", "T1543.002"]
    assert found["completion_ran"] is True


def test_16_of_18_incompatible_keeps_the_agent_launches_and_recommendation() -> None:
    found = _found(
        {
            "techniques_total": 18,
            "techniques_playable": 16,
            "incompatible_techniques": ["T1059.004", "T1543.002"],
            "incompatible_reason": "Linux-only",
            "completion_ran": True,
        }
    )
    out = scenario_mod.complete_ask(_LAUNCH_ASK, found, None, "APT-X")
    assert out["question"] == scenario_mod.PARTIAL_QUESTION
    assert "Launch on the target groups" in _labels(out) and "Launch on the Windows sample" in _labels(out)
    assert _recommended(out)["label"] == "Launch on the target groups"
    # Never "Complete the scenario" again: no completion can run the Linux-only techniques.
    assert not any("Complete" in label for label in _labels(out))
    context = str(out["context"])
    assert "\nPartial scenario: 16 of 18 techniques are playable" in context
    assert "T1059.004" in context and "T1543.002" in context
    # #6185: the reason is read under Full context.
    assert "Linux-only" not in context and "Linux-only" in str(out["context_full"])
    assert "not APT-X" not in context
    launch = next(o for o in out["options"] if o["label"] == "Launch on the target groups")
    assert scenario_mod.PARTIAL_RUN in launch["effect"] and "T1059.004" in launch["effect"]


def test_10_of_18_without_completion_offers_partial_launch_and_completion_never_cleanup() -> None:
    found = _found({"techniques_total": 18, "techniques_playable": 10, "missing_techniques": ["T1003", "T1021.001"]})
    ask = {**_LAUNCH_ASK, "options": [_LAUNCH_ASK["options"][2]], "recommendation": "groups"}
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    labels = _labels(out)
    assert any(label.startswith("Play the 10 playable techniques (8 not tested") for label in labels)
    assert "Complete the scenario, then validate" in labels
    assert scenario_mod.option_intent(_recommended(out)) != "cleanup"
    assert _recommended(out)["label"] == "Complete the scenario, then validate"


def test_completion_ran_with_emulable_techniques_left_is_not_offered_again() -> None:
    found = _found(
        {"techniques_total": 18, "techniques_playable": 16, "missing_techniques": ["T1003"], "completion_ran": True}
    )
    ask = {**_LAUNCH_ASK, "options": [_LAUNCH_ASK["options"][2]], "recommendation": "groups"}
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    labels = _labels(out)
    assert not any("Complete" in label for label in labels)
    assert any(label.startswith("Play the 16 playable techniques") for label in labels)
    assert _recommended(out)["label"].startswith("Play the 16 playable techniques")


def test_agent_completion_option_is_kept_once_a_completion_ran() -> None:
    # #5322: the agent has the liberty to complete again; only the stock completion is never re-added.
    found = _found({"techniques_total": 18, "techniques_playable": 16, "completion_ran": True})
    ask = {
        **_LAUNCH_ASK,
        "options": [
            *_LAUNCH_ASK["options"],
            {"key": "complete", "label": "Complete the scenario first", "effect": "x"},
        ],
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    assert "Complete the scenario first" in _labels(out)
    assert "Complete the scenario, then validate" not in _labels(out)


def test_zero_of_18_is_the_not_playable_card_with_the_agent_launches_kept() -> None:
    # #5322, #6474: validation is advice: the agent's launches and its recommendation stay.
    found = _found({"techniques_total": 18, "techniques_playable": 0})
    out = scenario_mod.complete_ask(_LAUNCH_ASK, found, None, "APT-X")
    assert out["question"] == scenario_mod.NOT_PLAYABLE_QUESTION
    assert "Launch on the target groups" in _labels(out) and "Launch on the Windows sample" in _labels(out)
    assert _recommended(out)["label"] == "Launch on the target groups"
    assert card_leads.has_lead(str(out["context"]), card_leads.NOT_PLAYABLE_LEAD)


def test_not_playable_fallback_never_recommends_the_cleanup() -> None:
    found = {"techniques_total": 4, "techniques_playable": 0, "techniques_missing": 4, "playable": False}
    ask = {
        "question": "Q?",
        "options": [
            {"key": "reject", "label": "Reject and clean up", "effect": "Delete the scenario."},
            {"key": "run", "label": "Launch", "effect": "runs"},
        ],
        "recommendation": "run",
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    assert scenario_mod.option_intent(_recommended(out)) != "cleanup"


def test_partial_patch_case_keeps_a_launch_that_says_it_does_not_close_the_case() -> None:
    found = _found({"techniques_total": 3, "techniques_playable": 2, "missing_techniques": ["T1003"]})
    out = scenario_mod.complete_ask(_LAUNCH_ASK, found, None, "APT-X", patch_case=True)
    launch = next(o for o in out["options"] if o["label"] == "Launch on the target groups")
    assert "does not close the case" in launch["effect"]
    assert scenario_mod.PARTIAL_RUN in launch["effect"]


def test_partial_card_is_idempotent() -> None:
    found = _found({"techniques_total": 18, "techniques_playable": 10, "missing_techniques": ["T1003"]})
    once = scenario_mod.complete_ask({**_LAUNCH_ASK, "options": []}, found, None, "APT-X")
    twice = scenario_mod.complete_ask(once, found, None, "APT-X")
    assert _labels(twice) == _labels(once) and twice["recommendation"] == once["recommendation"]
    assert twice["context"] == once["context"]


def test_partial_validation_names_the_untested_techniques_and_is_never_full() -> None:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db),
        case,
        {
            "scenario_id": _SCENARIO_ID,
            "url": _URL,
            "techniques_total": 18,
            "techniques_playable": 10,
            "missing_techniques": ["T1003", "T1021.001"],
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    partial = scenario_mod.partial_validation([row])
    assert partial is not None
    assert partial["ids"] == ["T1003", "T1021.001"]
    assert partial["conclusive"] is False
    # #5432: no launch recorded, so the played set is unknown, never the scenario's playability.
    assert "played set unknown" in partial["note"] and "10 of 18 techniques" in partial["note"]
    # #5529: the scenario's playability is never reported as played.
    assert partial["played"] is None
    assert "T1003" in partial["note"]


def test_partial_validation_of_incompatible_only_keeps_the_result_and_names_them() -> None:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db),
        case,
        {
            "scenario_id": _SCENARIO_ID,
            "techniques_total": 18,
            "techniques_playable": 16,
            "incompatible_techniques": ["T1059.004", "T1543.002"],
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    partial = scenario_mod.partial_validation([row])
    assert partial is not None and partial["conclusive"] is None
    assert "T1059.004" in partial["note"]


def test_full_scenario_has_no_partial_validation() -> None:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {"scenario_id": _SCENARIO_ID, "techniques_total": 3, "techniques_playable": 3},
        actor="a",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    assert scenario_mod.partial_validation([row]) is None


@pytest.mark.parametrize(
    ("provider", "expected"), [("openaev", True), (" OpenAEV ", True), ("nuclei", False), ("", False), (None, False)]
)
def test_only_the_scenario_provider_reads_the_untested_part(provider: str | None, expected: bool) -> None:
    assert scenario_mod.runs_scenario(provider) is expected


def test_legacy_figures_still_read() -> None:
    row = SimpleNamespace(
        kind=decision_notes.SCENARIO_KIND,
        at=datetime.now(UTC),
        to_value=_SCENARIO_ID,
        from_value="2/3|credential dumping",
        reason="S",
        evidence=None,
    )
    found = scenario_mod.scenario_of([row])
    assert found is not None
    assert found["techniques_playable"] == 2 and found["techniques_missing_emulable"] == 1
    assert found["playable_tests"] == "credential dumping" and found["completion_ran"] is False


@pytest.mark.parametrize(
    "raw",
    [
        {"techniques_total": 3, "techniques_playable": 2, "incompatible_techniques": ["not-an-id"]},
        {"techniques_total": 3, "techniques_playable": 2, "techniques_incompatible": 2},
        {
            "techniques_total": 3,
            "techniques_playable": 1,
            "incompatible_techniques": ["T1003"],
            "missing_techniques": ["T1003"],
        },
    ],
)
def test_record_scenario_refuses_inconsistent_technique_lists(raw: dict[str, Any]) -> None:
    with pytest.raises(rules.CaseRuleError):
        scenario_mod.record_scenario(
            cast(Any, _Db()), SimpleNamespace(id=uuid.uuid4()), {"scenario_id": _SCENARIO_ID, **raw}, actor="a"
        )
