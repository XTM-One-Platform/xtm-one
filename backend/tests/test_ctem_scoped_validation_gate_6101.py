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
- an ``approved_inject_ids`` sent as an empty list keeps the card too, unless an option runs the scenario;
- both seeded orchestrator personas carry the rule;
- every completion is idempotent.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import builtin_agents
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_scenario as scenario_mod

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


#: The first card of the reopened issue: close the case, or build the missing tests; nothing is launched.
_CLOSE_OR_BUILD_ASK: dict[str, Any] = {
    "question": "Close this case, or build the two missing tests first?",
    "context": "Two techniques were never tested on the case's hosts.",
    "options": [
        {"key": "A", "label": "Close the case as it stands", "effect": "The case closes; nothing is launched."},
        {
            "key": "B",
            "label": "Keep the case open and build the two missing tests",
            "effect": "Two tests are built, disabled; nothing runs until a new decision.",
        },
    ],
    "recommendation": "B",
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
    assert card_leads.has_lead(str(out["context"]), card_leads.PARTIAL_LEAD)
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
    assert card_leads.has_lead(str(out["context"]), card_leads.PARTIAL_LEAD)
    assert _complete(out, payload) == out


def test_the_scope_marker_is_read_from_the_payload() -> None:
    assert scenario_mod.is_scoped_gate({"validation_scope": "steps"})
    assert scenario_mod.is_scoped_gate({"validation_scope": "build"})
    assert scenario_mod.is_scoped_gate({"approved_inject_ids": ["i1"]})
    assert scenario_mod.is_scoped_gate({"planned_steps": [{"name": "s"}]})
    assert scenario_mod.is_scoped_gate({"approved_inject_ids": []})
    assert not scenario_mod.is_scoped_gate({"approved_inject_ids": []}, _LAUNCH_ASK)
    malformed_lists: list[Any] = [None, "", "i1", {}, [""], [None], [3]]
    for malformed in malformed_lists:
        assert not scenario_mod.is_scoped_gate({"approved_inject_ids": malformed})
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


def test_an_empty_approved_list_keeps_a_card_that_launches_nothing() -> None:
    payload: dict[str, Any] = {"approved_inject_ids": []}
    out = _complete(_CLOSE_OR_BUILD_ASK, payload)
    for field in ("question", "options", "recommendation"):
        assert out[field] == _CLOSE_OR_BUILD_ASK[field]
    assert card_leads.has_lead(str(out["context"]), card_leads.PARTIAL_LEAD)
    assert "Two techniques were never tested" in _full(out)
    assert _complete(out, payload) == out


def test_the_same_card_without_a_list_or_a_scope_is_unchanged() -> None:
    payloads: list[dict[str, Any]] = [{}, {"approved_inject_ids": None}, {"approved_inject_ids": "i1"}]
    for payload in payloads:
        out = _complete(_CLOSE_OR_BUILD_ASK, payload)
        assert out == scenario_mod.complete_ask(_CLOSE_OR_BUILD_ASK, _found(), None, "APT-X")
        assert out["question"] == scenario_mod.PARTIAL_QUESTION
        assert any(o["label"].startswith("Play the ") for o in out["options"])


def test_an_empty_list_beside_a_run_option_reads_as_missing() -> None:
    out = _complete(_LAUNCH_ASK, {"approved_inject_ids": []})
    assert out == _complete(_LAUNCH_ASK, None)
    # The completed card still offers the run, so the launch it approves reads the list the same way.
    assert not scenario_mod.launches_nothing({"approved_inject_ids": []}, out)
    # The build marker is explicit: no option wording turns it off.
    assert scenario_mod.keeps_agent_card(_LAUNCH_ASK, _BUILD)
    assert scenario_mod.launches_nothing(_BUILD, _LAUNCH_ASK)


@pytest.mark.parametrize(("ask", "reads_scopes"), [(_CLOSE_OR_BUILD_ASK, False), (_LAUNCH_ASK, True)])
async def test_the_sample_run_is_added_only_to_a_card_that_launches(
    monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any], reads_scopes: bool
) -> None:
    from app.services.ctem.reporting import scope_card_ask, validation_target_checks

    read: list[Any] = []

    async def case_assets(_db: Any, case_id: Any, _user_id: Any) -> list[Any]:
        read.append(case_id)
        return []

    monkeypatch.setattr(validation_target_checks, "case_assets", case_assets)
    key = "ctem:validation:3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5e"
    out = await scope_card_ask.complete_gate_ask(
        cast(Any, None), key, ask, payload={"approved_inject_ids": []}
    )
    assert out == ask and bool(read) is reads_scopes


@pytest.mark.parametrize("slug", ["ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator"])
def test_the_seeded_persona_carries_the_scope_rule(slug: str) -> None:
    path = Path(builtin_agents.__file__).parent / "seed_data" / "agent_persona" / f"{slug}.md"
    lines = path.read_text(encoding="utf-8").splitlines()
    (rule,) = [line for line in lines if line.startswith("- Scope of a validation gate")]
    for word in ("`validation_scope`", "`steps`", "`build`", "`approved_artefact`", "`ctem.close_without_retest`"):
        assert word in rule


def test_an_atomic_gate_keeps_its_own_path() -> None:
    payload = {scenario_mod.ATOMIC_SCOPE_KEY: scenario_mod.ATOMIC_SCOPE}
    out = scenario_mod.complete_ask(_RETEST_ASK, _found(), None, "APT-X", atomic=True)
    assert out["context"] == _RETEST_ASK["context"]
    assert scenario_mod.is_atomic_gate(payload) and not scenario_mod.is_scoped_gate(payload)
