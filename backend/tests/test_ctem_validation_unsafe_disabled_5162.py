# SPDX-License-Identifier: Apache-2.0

"""#5162: the unsafe-step warning names only the steps that would run, on options that run.

A step judged unsafe as built whose inject is disabled for safety in the scenario never runs: no option is
guarded for it. An option that launches nothing ("Nothing runs. Goes straight to the fix decision.") never
carries the warning. Launch options keep the warning, naming only the unsafe steps still enabled.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services.ctem.validation import validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"
_PARTIAL = {"techniques_total": 10, "techniques_playable": 8, "missing_techniques": ["T1003", "T1567.002"]}
_LAUNCH = "Launch on the target groups"
_SKIP = "Skip the test and go to the fix decision"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(unsafe: list[Any]) -> dict[str, Any]:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db),
        case,
        {"scenario_id": _SCENARIO_ID, "name": "APT emulation", "url": _URL, **_PARTIAL, "unsafe_steps": unsafe},
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found


def _ask(*options: tuple[str, str]) -> dict[str, Any]:
    return {
        "question": "Run?",
        "options": [
            {"key": chr(ord("a") + n), "label": label, "effect": effect} for n, (label, effect) in enumerate(options)
        ],
        "recommendation": "a",
    }


def _option(out: dict[str, Any], label: str) -> dict[str, Any]:
    return next(o for o in out["options"] if o["label"] == label)


_SMB = {"step": "Copy a file over SMB with no cleanup", "reason": "leaves a file on the share", "disabled": True}
_GUEST = {"step": "Create a Guest admin account", "reason": "adds a privileged account", "enabled": False}
_CREDS = {"step": "Copy browser credentials", "reason": "copies real passwords"}


def test_5162_all_unsafe_steps_disabled_add_no_warning() -> None:
    found = _found([_SMB, _GUEST])
    assert scenario_mod.runnable_unsafe_steps(found) == []
    out = scenario_mod.complete_ask(_ask((_LAUNCH, "Runs the scenario on 2 groups.")), found, None, "APT-X")
    launch = _option(out, _LAUNCH)
    assert "confirm" not in launch
    assert "run unless this option replaces them" not in launch["effect"]


def test_5162_mixed_steps_name_only_the_enabled_one() -> None:
    found = _found([_SMB, _CREDS])
    out = scenario_mod.complete_ask(_ask((_LAUNCH, "Runs the scenario on 2 groups.")), found, None, "APT-X")
    launch = _option(out, _LAUNCH)
    assert launch.get("confirm") is True
    assert launch["effect"].startswith(
        "Confirm: 1 step judged unsafe as built (Copy browser credentials), run unless this option replaces them."
    )
    assert "SMB" not in launch["effect"]


def test_5162_an_option_that_launches_nothing_gets_no_warning() -> None:
    found = _found([_CREDS])
    skip = {"label": _SKIP, "effect": "Nothing runs. Goes straight to the fix decision."}
    assert scenario_mod._runs(skip) is False
    out = scenario_mod.complete_ask(
        _ask((_LAUNCH, "Runs the scenario on 2 groups."), (skip["label"], skip["effect"])), found, None, "APT-X"
    )
    option = _option(out, _SKIP)
    assert "confirm" not in option
    assert not option["effect"].startswith("Confirm:")


def test_5162_negated_run_verbs_do_not_count_as_running() -> None:
    for effect in ("No test is launched.", "The scenario does not run.", "Closes the gate without running it."):
        assert scenario_mod._runs({"label": "Stop here", "effect": effect}) is False, effect


def test_5162_a_launch_option_with_enabled_unsafe_steps_keeps_the_warning() -> None:
    found = _found([_CREDS])
    out = scenario_mod.complete_ask(_ask((_LAUNCH, "Runs the scenario on 2 groups.")), found, None, "APT-X")
    launch = _option(out, _LAUNCH)
    assert launch.get("confirm") is True
    assert launch["effect"].startswith("Confirm: 1 step judged unsafe as built (Copy browser credentials)")


def test_5162_a_launch_replacing_the_unsafe_steps_once_they_are_disabled_gets_no_warning() -> None:
    # The agent replaced the unsafe steps and recorded them disabled: the launch runs nothing unsafe.
    found = _found([{**_CREDS, "enabled": False}])
    label = "Swap in decoys, then validate"
    out = scenario_mod.complete_ask(
        _ask((label, "Replaces the unsafe step by a decoy, then runs.")), found, None, "APT-X"
    )
    option = _option(out, label)
    assert "confirm" not in option
    assert "run unless this option replaces them" not in option["effect"]


def test_5162_free_text_disabled_in_the_step_name_keeps_the_step_guarded() -> None:
    # Review of #5165: wording alone never drops a step from the guard; only the structured flag does.
    for name in ("Create a Guest admin account (disabled)", "Create a Guest admin account (disabled for safety)"):
        found = _found([{"step": name, "reason": "adds a privileged account"}])
        assert [s["step"] for s in scenario_mod.runnable_unsafe_steps(found)] == ["Create a Guest admin account"]
        out = scenario_mod.complete_ask(_ask((_LAUNCH, "Runs the scenario on 2 groups.")), found, None, "APT-X")
        launch = _option(out, _LAUNCH)
        assert launch.get("confirm") is True
        assert launch["effect"].startswith("Confirm: 1 step judged unsafe as built (Create a Guest admin account)")


def test_5162_a_flagged_step_named_disabled_is_marked_once() -> None:
    found = _found([{"step": "Copy a file over SMB (disabled for safety)", "reason": "x", "disabled": True}])
    assert [s["step"] for s in scenario_mod.unsafe_steps(found)] == ["Copy a file over SMB (disabled)"]
    assert scenario_mod.runnable_unsafe_steps(found) == []


def test_5162_a_disabled_step_stays_on_the_record_marked_disabled() -> None:
    found = _found([_SMB])
    assert [s["step"] for s in scenario_mod.unsafe_steps(found)] == ["Copy a file over SMB with no cleanup (disabled)"]
