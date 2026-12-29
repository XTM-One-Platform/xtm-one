# SPDX-License-Identifier: Apache-2.0

"""#5091 and #5093: the validation gate card never offers an unsafe one-click launch and never counts a
technique disabled for safety as one without a payload.

#5091: on a partial scenario the stock "Play the N playable techniques" launch ("Launch the scenario as it
is.") is never added beside an agent option that already runs the scenario in another wording (swap in
decoys, local-only versions, the safe steps only), nor when the scenario records steps judged unsafe as
built; a kept launch that would run those steps names them and asks for a confirmation.

#5093: a technique whose inject carries a payload but was disabled for safety is recorded under
``disabled_techniques``, shown as its own reason, never counted as "without a payload", and the completion
rebuilds it as a new safe-by-design payload, never re-enabling it with a cleanup command (#6026).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.validation import validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"

_SAFE_ASK: dict[str, Any] = {
    "question": "How should the scenario run?",
    "context": "Two steps are unsafe as built: one copies browser passwords, one uploads a file to a public site.",
    "options": [
        {"key": "A", "label": "Swap in decoys, then validate", "effect": "Replaces the two unsafe steps with decoys."},
        {"key": "B", "label": "Use local-only versions, then validate", "effect": "The two steps stay on the host."},
        {"key": "C", "label": "Validate the 6 safe steps only", "effect": "The two unsafe steps are left out."},
        {"key": "D", "label": "Do not run and clean up", "effect": "Delete the scenario."},
    ],
    "recommendation": "A",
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


_PARTIAL = {"techniques_total": 10, "techniques_playable": 8, "missing_techniques": ["T1003", "T1567.002"]}


def test_5091_no_stock_launch_beside_agent_options_that_run_the_scenario() -> None:
    out = scenario_mod.complete_ask(_SAFE_ASK, _found(_PARTIAL), None, "APT-X")
    labels = _labels(out)
    assert not any(label.startswith("Play the ") for label in labels)
    assert not any("as it is" in str(o.get("effect")) for o in out["options"])
    assert _recommended(out)["label"] == "Swap in decoys, then validate"


def test_5091_no_stock_launch_when_the_agent_recommends_a_run_it_could_not_keep() -> None:
    ask = {
        "question": "Run?",
        "options": [
            {"key": "x", "label": "Execute on the sample hosts", "effect": "Runs the 8 steps on 3 hosts."},
            {"key": "y", "label": "Do not run and clean up", "effect": "Delete the scenario."},
        ],
        "recommendation": "x",
    }
    out = scenario_mod.complete_ask(ask, _found(_PARTIAL), None, "APT-X")
    assert not any(label.startswith("Play the ") for label in _labels(out))


def test_5091_unsafe_steps_drop_the_stock_launch_with_a_cleanup_only_ask() -> None:
    found = _found(
        {
            **_PARTIAL,
            "unsafe_steps": [
                {"step": "Copy browser credentials", "reason": "copies real passwords and cookies"},
                {"step": "Upload to file share", "reason": "sends a file to a public site"},
            ],
        }
    )
    assert [s["step"] for s in scenario_mod.unsafe_steps(found)] == ["Copy browser credentials", "Upload to file share"]
    ask = {
        "question": "Run?",
        "options": [{"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."}],
        "recommendation": "c",
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    assert not any(label.startswith("Play the ") for label in _labels(out))
    assert not any("as it is" in str(o.get("effect")) for o in out["options"])


def test_5091_a_kept_launch_that_runs_unsafe_steps_names_them_and_asks_a_confirmation() -> None:
    found = _found({**_PARTIAL, "unsafe_steps": [{"step": "Copy browser credentials", "reason": "real passwords"}]})
    ask = {
        "question": "Run?",
        "options": [
            {"key": "g", "label": "Launch on the target groups", "effect": "Runs the scenario on 2 groups."},
            {"key": "s", "label": "Validate the safe steps only", "effect": "Leaves the unsafe step out."},
        ],
        "recommendation": "s",
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    launch = next(o for o in out["options"] if o["label"] == "Launch on the target groups")
    assert launch.get("confirm") is True
    assert "Copy browser credentials" in launch["effect"] and "unsafe as built" in launch["effect"]
    # Whether an option leaves the steps out is never inferred from its wording: it is confirmed too.
    safe = next(o for o in out["options"] if o["label"] == "Validate the safe steps only")
    assert safe.get("confirm") is True and "Copy browser credentials" in safe["effect"]
    assert _recommended(out)["label"] == "Validate the safe steps only"


@pytest.mark.parametrize(
    ("label", "effect"),
    [
        ("Launch on the sample hosts", "Runs all 10 steps, unsafe ones included, without decoys."),
        ("Run on the safe sandbox group", "Runs the scenario on 2 hosts."),
        ("Start now and skip the review", "Plays every step as built."),
    ],
)
def test_5091_incidental_wording_never_skips_the_unsafe_confirmation(label: str, effect: str) -> None:
    found = _found({**_PARTIAL, "unsafe_steps": [{"step": "Copy browser credentials", "reason": "real passwords"}]})
    ask = {
        "question": "Run?",
        "options": [
            {"key": "g", "label": label, "effect": effect},
            {"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."},
        ],
        "recommendation": "g",
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    launch = next(o for o in out["options"] if o["label"] == label)
    assert launch.get("confirm") is True
    assert "Copy browser credentials" in launch["effect"]


def test_5091_without_agent_launch_or_unsafe_marker_the_stock_launch_stays() -> None:
    ask = {
        "question": "Run?",
        "options": [{"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."}],
        "recommendation": "c",
    }
    out = scenario_mod.complete_ask(ask, _found(_PARTIAL), None, "APT-X")
    assert any(label.startswith("Play the 8 playable techniques") for label in _labels(out))


_DISABLED = {
    "techniques_total": 20,
    "techniques_playable": 10,
    "missing_techniques": ["T1003", "T1005", "T1012", "T1016", "T1033", "T1046", "T1057", "T1082"],
    "disabled_techniques": [
        {"id": "T1018", "reason": "payload copies a file outside temp with no cleanup"},
        {"id": "T1021.002", "reason": "payload copies a file outside temp with no cleanup"},
    ],
}


def test_5093_disabled_techniques_are_their_own_reason_never_without_a_payload() -> None:
    found = _found(_DISABLED)
    assert found["techniques_disabled"] == 2 and found["techniques_missing_emulable"] == 8
    assert found["disabled_ids"] == ["T1018", "T1021.002"]
    gap = scenario_mod.untested(found)
    assert "8 without a payload" in gap["text"]
    assert "2 disabled for safety (T1018, T1021.002): payload copies a file outside temp" in gap["text"]
    assert "10 without a payload" not in gap["text"]
    ask = {
        "question": "Run?",
        "options": [{"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."}],
        "recommendation": "c",
    }
    out = scenario_mod.complete_ask(ask, found, None, "APT-X")
    card = str(out["context"]) + " ".join(f"{o['label']} {o.get('effect')}" for o in out["options"])
    assert "10 without a payload" not in card


def test_5093_completion_builds_the_missing_and_rebuilds_the_disabled_as_safe_payloads() -> None:
    ask = {
        "question": "Run?",
        "options": [{"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."}],
        "recommendation": "c",
    }
    out = scenario_mod.complete_ask(ask, _found(_DISABLED), None, "APT-X")
    completion = next(o for o in out["options"] if o["label"] == "Complete the scenario, then validate")
    assert "8 techniques that have none" in completion["effect"]
    assert "rebuilds the 2 techniques disabled for safety" in completion["effect"]
    assert "T1018" in completion["effect"] and "rebuilt as safe payloads" in completion["effect"]
    assert "re-enabled" not in completion["effect"] and "cleanup command" not in completion["effect"]


def test_5093_only_disabled_left_still_offers_the_cleanup_completion() -> None:
    found = _found({"techniques_total": 10, "techniques_playable": 8, "disabled_techniques": ["T1018", "T1021.002"]})
    assert scenario_mod.can_complete(found)
    completion = scenario_mod.completion_option(found)
    assert "builds no new payload" in completion["effect"]


def test_5093_a_technique_both_missing_and_disabled_is_refused() -> None:
    with pytest.raises(rules.CaseRuleError):
        _found({**_DISABLED, "missing_techniques": ["T1018", "T1003"]})


def test_5093_counts_over_total_are_refused() -> None:
    with pytest.raises(rules.CaseRuleError):
        _found({"techniques_total": 10, "techniques_playable": 9, "disabled_techniques": ["T1018", "T1021.002"]})


def test_5093_cases_without_disabled_render_as_before() -> None:
    found = _found({"techniques_total": 18, "techniques_playable": 10, "missing_techniques": ["T1003", "T1021.001"]})
    assert not found.get("techniques_disabled") and found["unsafe_steps"] == []
    assert found["figures"].startswith("10/18|")
    completion = scenario_mod.completion_option(found)
    assert completion == dict(scenario_mod.NOT_PLAYABLE_OPTIONS[0])
