# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#6100: a defect found on another rule while settling a gap is that rule's own tracked production change."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services import work_item_case_decision_fold as fold
from app.services.builtin_tools import ctem_cases
from tests.test_ctem_case_tools import env  # noqa: F401 (env: fixture)
from tests.test_detection_desk_no_response_production_change_5530 import (  # noqa: F401 (desk_env: fixture)
    RULE,
    SIM_X,
    _gate_env,
    _propose,
    desk_env,
)

OTHER_RULE = "Custom Detection 77"
CHANGE = "Give the alert title a per-run key, so each run raises its own alert instead of appending to an old one."
ROLLBACK = "Restore the previous alert title."


async def _rule_change(case_env: SimpleNamespace, **kw: Any) -> dict[str, Any]:
    args = {
        "action": "rule_change",
        "case_id": str(case_env.case.id),
        "simulation_id": SIM_X,
        "asset_id": "host-1",
        "technique": "T1115",
        "rule_id": OTHER_RULE,
        "remediation": CHANGE,
        "rollback": ROLLBACK,
        **kw,
    }
    parsed: dict[str, Any] = json.loads(await case_env.call("record_ctem_case_detection_gap", **args))
    return parsed


def _decisions(case_env: SimpleNamespace, rule: str) -> list[dict[str, Any]]:
    key = ctem_cases.production_change_rule_key(rule)
    return [i for i in case_env.items.values() if i["correlation_key"] == key]


async def test_a_defect_on_another_rule_is_its_own_rule_decision(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    gap = await _propose(desk_env, SIM_X, "T1115")
    defect = await _rule_change(desk_env)

    [own] = _decisions(desk_env, RULE)
    [other] = _decisions(desk_env, OTHER_RULE)
    assert own["id"] == gap["decision_item_id"] and other["id"] == defect["decision_item_id"]
    assert other["needs_human"] is True
    assert [o["key"] for o in other["ask"]["options"]] == ["apply", "accept_unmet", "declined"]
    assert other["ask"]["recommendation"] == "apply"
    payload = other["payload"]
    assert payload["gate"] == "ctem.production_change" and payload["rule_id"] == OTHER_RULE
    assert payload["change"] == CHANGE and payload["rollback"] == ROLLBACK
    [entry] = payload["changes"]
    assert entry["kind"] == ctem_cases.RULE_DEFECT == fold.RULE_DEFECT_KIND
    assert entry["case_id"] == str(desk_env.case.id) and entry["rollback"] == ROLLBACK
    assert defect["recorded"] == "rule_defect" and defect["production_change_key"] == other["correlation_key"]


async def test_the_gate_that_does_not_wait_files_nothing_and_says_apply_now(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    answer = await _rule_change(desk_env)
    assert desk_env.items == {}
    assert answer["apply_now"] is True and answer["decision_item_id"] is None


async def test_a_defect_seen_twice_is_one_entry_and_a_response_action_joins_it(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    first = await _rule_change(desk_env)
    again = await _rule_change(desk_env)
    assert again["deduplicated"] is True and again["joined"] is False
    assert first["decision_item_id"] == again["decision_item_id"]
    await _propose(desk_env, SIM_X, "T1059.001", rule_id=OTHER_RULE)
    [decision] = _decisions(desk_env, OTHER_RULE)
    kinds = sorted(str(c.get("kind") or "gap") for c in decision["payload"]["changes"])
    assert kinds == ["gap", "rule_defect"]


@pytest.mark.parametrize(
    "missing",
    [
        {"case_id": ""},
        {"rule_id": ""},
        {"remediation": " "},
        {"rollback": ""},
    ],
)
async def test_a_rule_change_needs_its_case_rule_change_and_rollback(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    missing: dict[str, str],
) -> None:
    _gate_env(monkeypatch, waits=True)
    answer = await desk_env.call(
        "record_ctem_case_detection_gap",
        **{
            "action": "rule_change",
            "case_id": str(desk_env.case.id),
            "rule_id": OTHER_RULE,
            "remediation": CHANGE,
            "rollback": ROLLBACK,
            "asset_id": "host-1",
            **missing,
        },
    )
    assert "Nothing was written" in answer and desk_env.items == {}


async def test_a_proposal_naming_another_rule_is_warned(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    warned = await _propose(
        desk_env,
        SIM_X,
        "T1115",
        remediation="Add the response action. Separately, rule 4242 appends to an old resolved alert.",
    )
    assert "4242" in warned["warning"] and "rule_change" in warned["warning"]
    clean = await _propose(desk_env, SIM_X, "T1105")
    assert "warning" not in clean


def test_other_rule_named_is_pure() -> None:
    assert ctem_cases.other_rule_named("Separately, rule 4242 appends to an old alert.", RULE) == "4242"
    assert ctem_cases.other_rule_named("Rule id ABC-12 needs a per-run key", "") == "ABC-12"
    assert ctem_cases.other_rule_named("The rule fired; add the response action.", RULE) is None
    assert ctem_cases.other_rule_named("rule 42 fired", "Custom Detection 42") is None
    assert ctem_cases.with_warning("not json", "w") == "not json"
    assert json.loads(ctem_cases.with_warning('{"a": 1}', "w")) == {"a": 1, "warning": "w"}


def test_no_card_of_the_case_folds_into_a_rule_defect_decision() -> None:
    defect = {"changes": [{"kind": "rule_defect", "case_id": "c"}]}
    assert fold.decides_card(defect, {"technique": "T1115", "root_cause": "no_response"}) is False
    assert fold.decides_card(defect, {"title": "an SLA brief"}) is False
    mixed = {"changes": [{"kind": "rule_defect"}, {"technique": "T1115"}]}
    assert fold.decides_card(mixed, {"technique": "T1115"}) is True


def test_the_desk_is_told_to_file_a_rule_defect_as_its_own_change() -> None:
    prompt = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]
    assert desk.RULE_DEFECT_RULE in prompt and "rule_change" in desk.RULE_DEFECT_RULE
    gate = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Gate answered")
    assert "rule_defect" in gate["prompt"]
    persona = Path(desk.__file__).parent / "seed_data" / "agent_persona" / "openaev-detection-desk-orchestrator.md"
    text = persona.read_text(encoding="utf-8")
    assert re.search(r"action `rule_change`", text) and "another" in text
