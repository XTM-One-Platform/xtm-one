# SPDX-License-Identifier: Apache-2.0

"""#4908: on the not-playable card of a patch case, an agent option that reads the installed build is the
version check: the stock "Read-only version check ... Its pass closes the case" is never added beside it
with the opposite outcome, "build" in a check's label is no completion, and a read that reached part of its
scope makes the stock check name its blocker."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import validation_scenario as scenario_mod

_ASK: dict[str, Any] = {
    "question": "How should the fix be validated?",
    "context": "The read-only build check reached 1 of 6 endpoints.",
    "options": [
        {
            "key": "A",
            "label": "Re-run the read-only Office build check",
            "effect": "Reads the Office build on the endpoints again; it cannot close the case on its own.",
        },
        {
            "key": "B",
            "label": "Read builds in the endpoint management sources",
            "effect": (
                "Reads the installed builds from the endpoint management sources; its pass does not close the "
                "case: a patch case closes on remediation evidence only."
            ),
        },
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "B",
}


def _claims(effect: str) -> set[str]:
    return {c for c in (measurement.clause_outcome(x) for x in measurement.clauses(effect)) if c is not None}


def test_a_build_read_is_a_version_read() -> None:
    assert scenario_mod._reads_version(_ASK["options"][0])
    assert scenario_mod._reads_version(_ASK["options"][1])
    assert not scenario_mod._reads_version(_ASK["options"][2])
    assert scenario_mod._reads_version({"label": "Read the installed version"})
    assert not scenario_mod._reads_version(scenario_mod.NOT_PLAYABLE_OPTIONS[0])


def test_build_as_a_verb_is_no_version_read() -> None:
    """Review of #4999 (P2): the verb "build" of a payload completion is no installed-build read."""
    option = {
        "key": "D",
        "label": "Complete the scenario",
        "effect": "Records the gaps and builds payloads for the missing techniques.",
    }
    assert not scenario_mod._reads_version(option)
    assert not scenario_mod._closes_patch_case(option)
    assert scenario_mod._intent(option) == "complete"
    assert not scenario_mod._reads_version({"label": "Record the gaps and build the missing payloads"})
    options, _ = scenario_mod._patch_options({**_ASK, "options": [option], "recommendation": "D"})
    labels = [o["label"] for o in options]
    assert scenario_mod.VERSION_CHECK_OPTION["label"] in labels
    kept = next(o for o in options if o["label"] == "Complete the scenario")
    assert scenario_mod.PATCH_CLOSING.strip() not in kept["effect"]


def test_build_in_a_check_label_is_no_completion() -> None:
    assert scenario_mod._intent(_ASK["options"][0]) is None
    assert scenario_mod._intent(scenario_mod.NOT_PLAYABLE_OPTIONS[0]) == "complete"
    assert scenario_mod._intent({"label": "Build the missing payloads"}) == "complete"


def test_no_stock_version_check_beside_an_agent_build_read() -> None:
    options, recommendation = scenario_mod._patch_options(_ASK)
    labels = [o["label"] for o in options]
    assert scenario_mod.VERSION_CHECK_OPTION["label"] not in labels
    # The agent's recommendation stands.
    by_key = {o["key"]: o for o in options}
    assert by_key[recommendation]["label"] == "Read builds in the endpoint management sources"
    # The stock completion is still offered: no agent option completes the scenario.
    assert scenario_mod.NOT_PLAYABLE_OPTIONS[0]["label"] in labels


def test_every_option_states_its_outcome_once_and_no_read_contradicts_another() -> None:
    options, _ = scenario_mod._patch_options(_ASK)
    reads = set()
    for option in options:
        claims = _claims(option["effect"])
        assert len(claims) <= 1, option["effect"]
        if scenario_mod._reads_version(option):
            reads |= claims
    assert len(reads) <= 1, reads


def test_the_card_is_idempotent() -> None:
    options, recommendation = scenario_mod._patch_options(_ASK)
    again, again_recommendation = scenario_mod._patch_options(
        {**_ASK, "options": options, "recommendation": recommendation}
    )
    assert again == options
    assert again_recommendation == recommendation


def test_a_partial_build_read_names_the_blocker() -> None:
    validations = [
        {
            "provider": "agent",
            "kind": "build check",
            "ref": "office-build",
            "result": "passed",
            "at": "2026-12-11T08:00:00+00:00",
            "note": "Read-only Office build check reached 1 of 6 in-scope endpoints.",
        }
    ]
    ran, failed = scenario_mod.case_checks(validations, [SimpleNamespace(kind="other", at=None)])
    assert ran == 1
    assert failed is True
    ask = {**_ASK, "options": [{"key": "A", "label": "Validate manually", "effect": "An analyst tests it."}]}
    options, recommendation = scenario_mod._patch_options(ask, version_check_failed=failed)
    check = next(o for o in options if o["label"] == scenario_mod.VERSION_CHECK_OPTION["label"])
    assert check["effect"] == scenario_mod.VERSION_CHECK_FAILED_EFFECT
    assert "every in-scope endpoint" not in check["effect"]
    assert recommendation != check["key"]


def test_a_result_count_is_no_partial_read() -> None:
    """Review of #4999 (P3): a conclusive read reporting a result count is complete."""
    validations = [
        {
            "kind": "version check",
            "ref": "r",
            "result": "passed",
            "at": "2026-12-11T08:00:00+00:00",
            "note": "4 of 6 endpoints patched; 4 of 6 endpoints are on the fixed build.",
        }
    ]
    assert scenario_mod.case_checks(validations, []) == (1, False)


def test_a_complete_read_is_not_a_blocker() -> None:
    validations = [
        {
            "kind": "version check",
            "ref": "r",
            "result": "passed",
            "at": "2026-12-11T08:00:00+00:00",
            "note": "Read 6 of 6 endpoints.",
        }
    ]
    assert scenario_mod.case_checks(validations, []) == (1, False)
