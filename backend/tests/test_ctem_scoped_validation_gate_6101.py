# SPDX-License-Identifier: Apache-2.0

"""#6101: a scoped validation gate (a step re-test, a build step) keeps the agent's card on a partial scenario.

Pinned without a database and without OpenAEV:
- a build gate (``validation_scope: build``) keeps the agent's question, exactly its options and its
  recommendation: no stock launch, manual validation or cleanup, the partial line in the context only;
- the scope is never inferred from option wording: a whole-scenario card whose options build payloads keeps
  the stock run-as-is option (#5322);
- a scoped option that runs injects keeps the unsafe-step and re-enable confirmations (#5091, #6026);
- a single-inject re-test (``approved_inject_ids``) and a ``planned_steps`` re-test keep question and options;
- ``validation_scope`` ``steps`` / ``build`` mark a gate scoped; ``atomic`` keeps its own path (#4913);
- a whole-scenario gate with no scope field is unchanged (#4817, #5322);
- a scoped gate gets no case-wide overlap lead (#6043); every completion is idempotent.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services import ctem_validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"

_BUILD_ASK: dict[str, Any] = {
    "question": "Build the test steps for the techniques never tested on the host?",
    "context": "Five techniques were never tested on this host.",
    "options": [
        {"key": "A", "label": "Build the five steps", "effect": "Builds five steps, disabled; nothing is launched."},
        {"key": "B", "label": "Build three steps", "effect": "Builds the three safest steps; nothing is launched."},
        {"key": "C", "label": "Do not build", "effect": "Nothing is built."},
    ],
    "recommendation": "A",
}

_RETEST_ASK: dict[str, Any] = {
    "question": "Re-test the credential dumping step after the fix?",
    "context": "The fix was deployed on the case's host.",
    "options": [
        {"key": "A", "label": "Re-run the step on the case host", "effect": "Runs the one step on one device."},
        {"key": "B", "label": "Wait for the next window", "effect": "Nothing runs now."},
    ],
    "recommendation": "A",
}

_LAUNCH_ASK: dict[str, Any] = {
    "question": "Launch the validation scenario?",
    "context": "16 of the 18 techniques can now be tested.",
    "options": [
        {"key": "groups", "label": "Launch on the target groups", "effect": "Runs the scenario on 2 groups."},
        {"key": "do_not_run", "label": "Do not run and clean up", "effect": "Delete the scenario."},
    ],
    "recommendation": "groups",
}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(**extra: Any) -> dict[str, Any]:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {
            "scenario_id": _SCENARIO_ID,
            "name": "APT emulation",
            "url": _URL,
            "techniques_total": 14,
            "techniques_playable": 9,
            "missing_techniques": ["T1003", "T1021.001"],
            **extra,
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None and scenario_mod.is_partial(found)
    return found


def _complete(ask: dict[str, Any], payload: object) -> dict[str, Any]:
    scoped = scenario_mod.keeps_agent_card(ask, payload)
    return scenario_mod.complete_ask(ask, _found(), None, "APT-X", scoped=scoped)


def _full(out: dict[str, Any]) -> str:
    return str(out.get("context_full") or out.get("context") or "")


_BUILD = {"validation_scope": "build"}


def test_a_build_gate_keeps_the_agent_question_options_and_recommendation() -> None:
    out = _complete(_BUILD_ASK, _BUILD)
    assert out["question"] == _BUILD_ASK["question"]
    assert out["options"] == _BUILD_ASK["options"]
    assert out["recommendation"] == "A"
    assert not any(o["label"].startswith("Play the ") for o in out["options"])
    assert str(out["context"]).startswith(scenario_mod.PARTIAL_LEAD)
    assert "Five techniques were never tested" in _full(out)
    assert [link["url"] for link in out["links"]] == [_URL]
    assert _complete(out, _BUILD) == out


@pytest.mark.parametrize(
    "payload",
    [
        {"approved_inject_ids": ["inject-1"], "retest_ids": ["r-1"]},
        {"planned_steps": [{"name": "step 1"}, {"name": "step 2"}, {"name": "step 3"}, {"name": "step 4"}]},
        {"retest_ids": ["r-1"]},
        {"validation_scope": "steps"},
        {"validation_scope": " Build "},
    ],
)
def test_a_scoped_re_test_keeps_question_and_options(payload: dict[str, Any]) -> None:
    out = _complete(_RETEST_ASK, payload)
    assert out["question"] == _RETEST_ASK["question"]
    assert out["options"] == _RETEST_ASK["options"]
    assert out["recommendation"] == "A"
    labels = [o["label"] for o in out["options"]]
    assert "Complete the scenario, then validate" not in labels and "Validate manually" not in labels
    assert scenario_mod.PARTIAL_RUN not in " ".join(o["effect"] for o in out["options"])
    assert str(out["context"]).startswith(scenario_mod.PARTIAL_LEAD)
    assert _complete(out, payload) == out


def test_the_scope_marker_is_read_from_the_payload() -> None:
    assert scenario_mod.is_scoped_gate({"validation_scope": "steps"})
    assert scenario_mod.is_scoped_gate({"validation_scope": "build"})
    assert scenario_mod.is_scoped_gate({"approved_inject_ids": ["i1"]})
    assert scenario_mod.is_scoped_gate({"planned_steps": [{"name": "s"}]})
    assert not scenario_mod.is_scoped_gate({"approved_inject_ids": []})
    assert not scenario_mod.is_scoped_gate({"planned_steps": []})
    assert not scenario_mod.is_scoped_gate({"validation_scope": "atomic"})
    assert not scenario_mod.is_scoped_gate({})
    assert not scenario_mod.is_scoped_gate(None)


def test_the_scope_is_never_inferred_from_option_wording() -> None:
    # Review of #6105: a whole-scenario card whose agent options build payloads stays a whole-scenario card.
    ask = {
        "question": "Complete the scenario?",
        "context": "Two techniques have no payload.",
        "options": [
            {"key": "A", "label": "Build the missing payloads", "effect": "Adds two payloads; nothing runs."},
            {"key": "B", "label": "Prepare the steps", "effect": "Drafts the steps."},
        ],
        "recommendation": "A",
    }
    assert not scenario_mod.keeps_agent_card(ask, None)
    assert not scenario_mod.keeps_agent_card(_BUILD_ASK, None)
    out = _complete(ask, None)
    assert out == scenario_mod.complete_ask(ask, _found(), None, "APT-X")
    assert out["question"] == scenario_mod.PARTIAL_QUESTION
    assert any(o["label"].startswith("Play the ") for o in out["options"])


def test_a_scoped_run_option_keeps_the_unsafe_step_confirmation() -> None:
    # Review of #6105: a step re-test runs scenario injects, so the #5091 guard stays on its run option.
    found = _found(unsafe_steps=[{"step": "Dump LSASS", "reason": "touches the production host"}])
    assert scenario_mod.runnable_unsafe_steps(found)
    payload = {"retest_ids": ["r-1"]}
    out = scenario_mod.complete_ask(_RETEST_ASK, found, None, "APT-X", scoped=True)
    run, wait = out["options"]
    assert run["confirm"] is True and run["effect"].startswith("Confirm: ") and "Dump LSASS" in run["effect"]
    assert wait == _RETEST_ASK["options"][1]
    assert [o["key"] for o in out["options"]] == ["A", "B"] and out["recommendation"] == "A"
    assert out["question"] == _RETEST_ASK["question"]
    again = scenario_mod.complete_ask(out, found, None, "APT-X", scoped=scenario_mod.keeps_agent_card(out, payload))
    assert again == out


def test_a_whole_scenario_gate_is_unchanged() -> None:
    assert not scenario_mod.keeps_agent_card(_LAUNCH_ASK, None)
    out = _complete(_LAUNCH_ASK, None)
    assert out == scenario_mod.complete_ask(_LAUNCH_ASK, _found(), None, "APT-X")
    assert out["question"] == scenario_mod.PARTIAL_QUESTION


def test_an_atomic_gate_keeps_its_own_path() -> None:
    payload = {scenario_mod.ATOMIC_SCOPE_KEY: scenario_mod.ATOMIC_SCOPE}
    out = scenario_mod.complete_ask(_RETEST_ASK, _found(), None, "APT-X", atomic=True)
    assert out["context"] == _RETEST_ASK["context"]
    assert scenario_mod.is_atomic_gate(payload) and not scenario_mod.is_scoped_gate(payload)


async def test_a_scoped_gate_gets_no_overlap_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_cases_store as store
    from app.services import ctem_cases_view as view

    calls: list[Any] = []

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        calls.append(ids)
        return {ids[0]: []}

    monkeypatch.setattr(store, "events_of", _events_of)
    monkeypatch.setattr(view, "overlap_sentence", lambda _events, _removals=None: "Overlap: two changes on T1003.")
    key = f"ctem:validation:{uuid.uuid4()}"
    for ask, payload in ((_BUILD_ASK, _BUILD), (_RETEST_ASK, {"approved_inject_ids": ["i1"]})):
        out = await scenario_mod.with_overlap_lead(None, key, ask, payload=payload)  # type: ignore[arg-type]
        assert out == ask
    assert calls == []
    led = await scenario_mod.with_overlap_lead(None, key, _LAUNCH_ASK)  # type: ignore[arg-type]
    assert str(led["context"]).startswith(scenario_mod.OVERLAP_LEAD)
