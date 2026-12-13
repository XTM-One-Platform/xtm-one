# SPDX-License-Identifier: Apache-2.0

"""#5322: a not-playable validation card always offers a run of the scenario as it is.

Validation is advice, never a block: before a completion pass the completion is recommended and the run is
still offered; after the pass (placeholders left, or a scenario the operator completed by hand in OpenAEV)
the agent's choice wins and the run as it is is the fallback, never the cleanup. The agent's launches are
kept, each naming what it does not test.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services import ctem_validation_scenario as scenario_mod
from app.services.decision_ask import MAX_EFFECT_CHARS, normalize_ask

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"

_STOCK_ASK: dict[str, Any] = {
    "question": "How should the case be validated?",
    "context": "The scenario was built from the threat package.",
    "options": [],
}

_LAUNCH_ASK: dict[str, Any] = {
    "question": "Launch the validation scenario?",
    "context": "The scenario still holds placeholder steps.",
    "options": [
        {"key": "groups", "label": "Launch on the target groups", "effect": "Runs the scenario on 2 groups."},
        {"key": "manual", "label": "Validate manually", "effect": "A person tests the threat."},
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


def _by_label(out: dict[str, Any], label: str) -> dict[str, Any]:
    return next(o for o in out["options"] if o["label"] == label)


def test_before_a_completion_the_completion_is_recommended_and_the_run_offered() -> None:
    found = _found({"techniques_total": 6, "techniques_playable": 0, "missing_techniques": ["T1003"]})
    out = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X")
    assert out["question"] == scenario_mod.NOT_PLAYABLE_QUESTION
    assert scenario_mod.RUN_AS_IS_LABEL in _labels(out)
    assert _recommended(out)["label"] == "Complete the scenario, then validate"
    run = _by_label(out, scenario_mod.RUN_AS_IS_LABEL)
    assert "complete it by hand in OpenAEV" in run["effect"]
    assert "Not tested: 6 without a payload" in run["effect"]
    assert len(run["effect"]) <= MAX_EFFECT_CHARS
    assert normalize_ask(out) is not None


def test_after_a_completion_pass_with_placeholders_the_run_is_offered_and_recommended() -> None:
    found = _found({"techniques_total": 6, "techniques_playable": 0, "completion_ran": True})
    out = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X")
    labels = _labels(out)
    assert "Complete the scenario, then validate" not in labels
    assert _recommended(out)["label"] == scenario_mod.RUN_AS_IS_LABEL
    assert scenario_mod.option_intent(_recommended(out)) != "cleanup"


def test_after_a_completion_pass_the_agent_launch_and_its_choice_are_kept() -> None:
    found = _found({"techniques_total": 6, "techniques_playable": 0, "completion_ran": True})
    out = scenario_mod.complete_ask(_LAUNCH_ASK, found, None, "APT-X")
    assert _recommended(out)["label"] == "Launch on the target groups"
    assert scenario_mod.PARTIAL_RUN in _recommended(out)["effect"]
    # The agent already runs the scenario: no stock run beside it.
    assert scenario_mod.RUN_AS_IS_LABEL not in _labels(out)


def test_before_a_completion_the_agent_launch_is_kept_and_the_completion_advised() -> None:
    found = _found({"techniques_total": 6, "techniques_playable": 0})
    out = scenario_mod.complete_ask(_LAUNCH_ASK, found, None, "APT-X")
    assert "Launch on the target groups" in _labels(out)
    assert _recommended(out)["label"] == "Complete the scenario, then validate"


def test_a_non_run_agent_choice_wins_before_a_completion() -> None:
    found = _found({"techniques_total": 6, "techniques_playable": 0})
    out = scenario_mod.complete_ask({**_LAUNCH_ASK, "recommendation": "manual"}, found, None, "APT-X")
    assert _recommended(out)["label"] == "Validate manually"


def test_patch_case_offers_the_run_and_never_closes_the_case_on_it() -> None:
    found = _found({"techniques_total": 3, "techniques_playable": 0, "completion_ran": True})
    out = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X", patch_case=True)
    run = _by_label(out, scenario_mod.RUN_AS_IS_LABEL)
    assert "does not close the case" in run["effect"]
    # The passive version read-back stays the advice on a patch case.
    assert _recommended(out)["label"] == scenario_mod.VERSION_CHECK_OPTION["label"]


def test_patch_case_run_keeps_its_untested_part_within_the_cap_on_a_long_list() -> None:
    # Review of #5327: the case-closing prefix is fitted before the untested part, so a long list of named
    # techniques never pushes "Not tested" and PARTIAL_RUN past the cap.
    missing = ["T1003.001", "T1059.001", "T1218.011", "T1547.001", "T1562.001", "T1070.004"]
    found = _found({"techniques_total": 6, "techniques_playable": 0, "missing_techniques": missing})
    for raw in (
        found,
        _found(
            {"techniques_total": 6, "techniques_playable": 0, "missing_techniques": missing, "completion_ran": True}
        ),
    ):
        once = scenario_mod.complete_ask(_STOCK_ASK, raw, None, "APT-X", patch_case=True)
        run = _by_label(once, scenario_mod.RUN_AS_IS_LABEL)
        assert len(run["effect"]) <= MAX_EFFECT_CHARS
        assert run["effect"].startswith(scenario_mod.PATCH_AGENT_NOT_CLOSING.strip())
        assert "Not tested: " in run["effect"] and run["effect"].endswith(scenario_mod.PARTIAL_RUN)
        normalized = normalize_ask(once)
        assert normalized is not None
        assert _by_label(normalized, scenario_mod.RUN_AS_IS_LABEL)["effect"] == run["effect"]
        twice = scenario_mod.complete_ask(once, raw, None, "APT-X", patch_case=True)
        assert twice["options"] == once["options"]


def test_the_16_of_18_shape_is_a_partial_launch_card() -> None:
    # The partner shape: 16 playable, 2 not runnable on the scoped platforms, after a completion.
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
    assert _recommended(out)["label"] == "Launch on the target groups"


def test_16_of_18_with_placeholders_after_a_pass_keeps_the_launch() -> None:
    found = _found(
        {"techniques_total": 18, "techniques_playable": 16, "missing_techniques": ["T1003"], "completion_ran": True}
    )
    out = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X")
    assert _recommended(out)["label"].startswith("Play the 16 playable techniques")


def test_the_card_is_idempotent() -> None:
    for raw in (
        {"techniques_total": 6, "techniques_playable": 0},
        {"techniques_total": 6, "techniques_playable": 0, "completion_ran": True},
    ):
        found = _found(raw)
        for patch_case in (False, True):
            once = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X", patch_case=patch_case)
            twice = scenario_mod.complete_ask(once, found, None, "APT-X", patch_case=patch_case)
            assert twice["options"] == once["options"]
            assert twice["recommendation"] == once["recommendation"]


def test_unsafe_steps_get_no_stock_run() -> None:
    found = _found(
        {
            "techniques_total": 6,
            "techniques_playable": 0,
            "completion_ran": True,
            "unsafe_steps": [{"name": "Wipe the volume shadow copies", "reason": "destructive"}],
        }
    )
    out = scenario_mod.complete_ask(_STOCK_ASK, found, None, "APT-X")
    if scenario_mod.runnable_unsafe_steps(found):
        assert scenario_mod.RUN_AS_IS_LABEL not in _labels(out)
    assert scenario_mod.option_intent(_recommended(out)) != "cleanup"
