# SPDX-License-Identifier: Apache-2.0

"""#5104: the unsafe-step warning never costs a launch option its platform closing sentence.

The warning ("Confirm: N steps judged unsafe as built (a, b, c), run unless this option replaces them.") leads
the effect and the platform's closing sentence stays last: what a launch does not test then that a run
validates only the playable part (#4817, #5075), or the case-closing rule of a patch option (#2683, #4588).
The option's own text between them is shortened at a sentence end first, then the warning names fewer steps;
the whole stays within the effect cap and never ends in the cut mark.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"
_PARTIAL = {"techniques_total": 10, "techniques_playable": 8, "missing_techniques": ["T1003", "T1567.002"]}
_UNSAFE = [
    {"step": "Copy browser credentials from the default profile", "reason": "copies real passwords"},
    {"step": "Upload the archive to a public file share", "reason": "sends a file to a public site"},
    {"step": "Disable the endpoint protection service", "reason": "leaves the host unprotected"},
]
_LONG_EFFECT = (
    "Runs the scenario on the two target groups of the finance segment during the agreed window. "
    "Each host gets the payloads in the order the threat uses them, with the cleanup commands queued after. "
    "The results come back on the case as soon as the run ends, with the expectations of every inject. "
    "The team is told before the run starts."
)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(raw: dict[str, Any]) -> dict[str, Any]:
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


def _ask(label: str) -> dict[str, Any]:
    return {
        "question": "Run?",
        "options": [
            {"key": "g", "label": label, "effect": _LONG_EFFECT},
            {"key": "c", "label": "Do not run and clean up", "effect": "Delete the scenario."},
        ],
        "recommendation": "g",
    }


def _option(out: dict[str, Any], label: str) -> dict[str, Any]:
    return next(o for o in out["options"] if o["label"] == label)


def _assert_guarded(effect: str, closing: str) -> None:
    assert len(effect) <= MAX_EFFECT_CHARS
    assert effect.startswith("Confirm: 3 steps judged unsafe as built")
    assert "run unless this option replaces them." in effect
    assert effect.endswith(closing)
    assert CUT_MARK not in effect


def test_5104_a_threat_launch_keeps_its_coverage_sentence_with_three_unsafe_steps() -> None:
    found = _found({**_PARTIAL, "unsafe_steps": _UNSAFE})
    label = "Launch on the target groups"
    out = scenario_mod.complete_ask(_ask(label), found, None, "APT-X")
    launch = _option(out, label)
    assert launch.get("confirm") is True
    _assert_guarded(launch["effect"], scenario_mod.PARTIAL_RUN)
    # The option's own text is shortened at a sentence end, its first sentence kept.
    assert "Runs the scenario on the two target groups" in launch["effect"]


def test_5104_a_patch_agent_option_keeps_its_case_closing_rule_with_three_unsafe_steps() -> None:
    found = _found({**_PARTIAL, "unsafe_steps": _UNSAFE})
    label = "Swap in decoys, then validate"
    out = scenario_mod.complete_ask(_ask(label), found, None, "APT-X", patch_case=True)
    option = _option(out, label)
    assert option.get("confirm") is True
    _assert_guarded(option["effect"], scenario_mod.PATCH_AGENT_NOT_CLOSING.strip())


def test_5104_a_patch_launch_keeps_both_its_case_closing_rule_and_its_coverage_sentence() -> None:
    found = _found({**_PARTIAL, "unsafe_steps": _UNSAFE})
    label = "Launch on the target groups"
    out = scenario_mod.complete_ask(_ask(label), found, None, "APT-X", patch_case=True)
    launch = _option(out, label)
    assert launch.get("confirm") is True
    _assert_guarded(launch["effect"], scenario_mod.PARTIAL_RUN)
    assert scenario_mod.PATCH_AGENT_NOT_CLOSING.strip() in launch["effect"]


def test_5104_the_warning_names_fewer_steps_before_the_closing_sentence_is_dropped() -> None:
    steps = [{"step": f"Step {n} " + "x" * 50, "reason": "r"} for n in range(3)]
    tail = scenario_mod.PATCH_AGENT_NOT_CLOSING.strip()
    sentence = "A" * 160 + "."
    out = scenario_mod._guarded_effect(steps, f"{sentence} {tail}")
    assert len(out) <= MAX_EFFECT_CHARS and out.endswith(tail)
    assert out.startswith("Confirm: 3 steps judged unsafe as built")
    # The sentence fits under no warning naming three or two steps: one step is named, the sentence kept whole,
    # never a cut prefix under the longer warning.
    assert "(Step 0 " in out and "and 2 more)" in out and "Step 1 " not in out
    assert sentence in out and CUT_MARK not in out


def test_5104_a_cut_prefix_comes_only_when_no_warning_leaves_room_for_a_whole_sentence() -> None:
    steps = [{"step": f"Step {n} " + "x" * 50, "reason": "r"} for n in range(3)]
    tail = scenario_mod.PATCH_AGENT_NOT_CLOSING.strip()
    out = scenario_mod._guarded_effect(steps, "A" * 400 + ". " + tail)
    assert len(out) <= MAX_EFFECT_CHARS and out.endswith(tail)
    assert out.startswith("Confirm: 3 steps judged unsafe as built (Step 0 ")
    assert "Step 2 " in out and CUT_MARK in out


def test_5104_an_effect_that_fits_is_the_warning_then_the_effect_as_before() -> None:
    steps = [{"step": "Copy browser credentials", "reason": "real passwords"}]
    out = scenario_mod._guarded_effect(steps, "Runs the scenario on 2 groups.")
    assert out == (
        "Confirm: 1 step judged unsafe as built (Copy browser credentials), run unless this option replaces them. "
        "Runs the scenario on 2 groups."
    )


def test_5104_without_unsafe_steps_the_launch_effect_is_unchanged() -> None:
    label = "Launch on the target groups"
    out = scenario_mod.complete_ask(_ask(label), _found(_PARTIAL), None, "APT-X")
    launch = _option(out, label)
    assert "confirm" not in launch
    assert not launch["effect"].startswith("Confirm:")


def test_5104_a_guarded_effect_is_not_guarded_twice() -> None:
    found = _found({**_PARTIAL, "unsafe_steps": _UNSAFE})
    label = "Launch on the target groups"
    first = scenario_mod.complete_ask(_ask(label), found, None, "APT-X")
    again = scenario_mod.complete_ask(first, found, None, "APT-X")
    effect = _option(again, label)["effect"]
    assert effect.count("Confirm: ") == 1
    _assert_guarded(effect, scenario_mod.PARTIAL_RUN)
