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

"""#5530: a no_response gap on a known rule is one production change on that rule, never a person card."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.services.builtin_tools import ctem_cases
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_case_tools import AGENT, _case, env  # noqa: F401 (env: fixture)

SIM_X, SIM_Y = "exercise-x", "exercise-y"
RULE = "Custom Detection 42"
PERSON_QUESTION = "Add a prevention or response action to the existing detection?"


def _gate_env(monkeypatch: pytest.MonkeyPatch, *, waits: bool) -> None:
    """The case's fleet declares ctem.production_change, pinned to wait or to run."""
    from app.services import fleet_autonomy
    from app.services.ctem.cases import case_routing as ctem_case_routing

    fleet_id = uuid.uuid4()

    async def _owner(_db: object, _case: object) -> dict[str, Any]:
        return {"slug": "detection-desk", "name": "Detection desk", "active": True, "fleet_id": fleet_id}

    async def _autonomy(_db: object, _fleet: object) -> tuple[str, list[dict[str, str]]]:
        return "low", [{"key": "ctem.production_change", "impact": "high", "pin": "wait" if waits else "run"}]

    monkeypatch.setattr(ctem_case_routing, "owner_view", _owner)
    monkeypatch.setattr(fleet_autonomy, "fleet_autonomy_for_run", _autonomy)


@pytest.fixture
def desk_env(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """Case X validated by SIM_X, case Y by SIM_Y; items deduplicated on their key, payload kept."""
    from app.services import work_item as work_item_module

    env.other = _case(title="Harden the laptop fleet")
    by_sim = {SIM_X: env.case.id, SIM_Y: env.other.id}

    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list[uuid.UUID]:
        return [by_sim[ref]] if provider == "openaev" and ref in by_sim else []

    cases = {env.case.id: env.case, env.other.id: env.other}
    rows = [CtemCaseIssue(case_id=env.case.id, source="opencti", external_id="vuln--1", open=True)]

    async def _get(_db: object, case_id: object, *, organization_id: object, **_options: object) -> object:
        if case_id not in cases:
            return None
        events = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.case_id == case_id]
        return cases[case_id], rows, events

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    monkeypatch.setattr(store, "get_case", _get)
    env.items = {}
    env.updates = []

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        live = next((i for i in env.items.values() if i["correlation_key"] == key and i["status"] == "open"), None)
        if kw.get("dedupe") and live:
            return {**live, "deduplicated": True}
        item_id = f"item-{len(env.items) + 1}"
        env.items[item_id] = {"id": item_id, "status": "open", **kw}
        return {"id": item_id, "payload": kw.get("payload")}

    async def _update(item_id: str, **kw: Any) -> dict[str, str]:
        env.updates.append((item_id, kw))
        if kw.get("payload") is not None:
            env.items[item_id]["payload"] = kw["payload"]
        return {"id": item_id}

    async def _list(**kw: Any) -> list[dict[str, Any]]:
        prefix = str(kw.get("correlation_key_prefix") or "")
        return [
            {"created_at": "2026-12-14T10:00:00", **i}
            for i in env.items.values()
            if prefix and i["status"] == "open" and str(i["correlation_key"]).startswith(prefix)
        ]

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    monkeypatch.setattr(work_item_module, "list_work_items", _list)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, technique: str, **kw: Any) -> dict[str, Any]:
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": simulation,
        "decision_key": f"{desk.REMEDIATION_PREFIX}host-1:{technique}:no_response",
        "inject_id": f"inj-{technique}",
        "asset_id": "host-1",
        "technique": technique,
        "root_cause": "no_response",
        "missing": ["prevention"],
        "remediation": "The custom detection fired; add the response action.",
        "rule_id": RULE,
        "response_action": "Quarantine file",
        **kw,
    }
    answer = await case_env.call("record_ctem_case_detection_gap", **args)
    parsed: dict[str, Any] = json.loads(answer)
    return parsed


def _person_cards(case_env: SimpleNamespace) -> list[dict[str, Any]]:
    return [i for i in case_env.items.values() if (i.get("ask") or {}).get("question") == PERSON_QUESTION]


async def test_a_single_change_files_the_production_change_decision_not_a_person_card(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_env(monkeypatch, waits=True)
    answer = await _propose(desk_env, SIM_X, "T1518.001", response_action="Collect investigation package")

    assert _person_cards(desk_env) == []
    [item] = desk_env.items.values()
    key = ctem_cases.production_change_rule_key(RULE)
    assert item["correlation_key"] == key == "ctem:production-change:rule:custom-detection-42"
    assert key.startswith(desk.RULE_CHANGE_PREFIX)
    assert item["needs_human"] is True and item["owner_agent_id"] == AGENT
    ask = item["ask"]
    assert [o["key"] for o in ask["options"]] == ["apply", "accept_unmet", "declined"]
    assert ask["recommendation"] == "apply"
    assert item["payload"]["gate"] == "ctem.production_change"
    assert item["payload"]["rule_id"] == RULE
    assert [c["technique"] for c in item["payload"]["changes"]] == ["T1518.001"]
    assert answer["gate"] == "ctem.production_change" and answer["decision_item_id"] == item["id"]
    assert answer["production_change_key"] == key
    # The gap is on the case's history, naming the decision.
    [event] = [r for r in desk_env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "detection_gap"]
    evidence = json.loads(event.evidence or "{}")
    assert evidence["item_id"] == item["id"] and evidence["response_action"] == "Collect investigation package"


async def test_a_gate_that_does_not_wait_files_nothing_and_says_apply_now(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_env(monkeypatch, waits=False)
    answer = await _propose(desk_env, SIM_X, "T1555.004", response_action="Initiate investigation")

    assert desk_env.items == {}
    assert answer["apply_now"] is True and answer["decision_item_id"] is None
    gates = [r for r in desk_env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in gates] == [("ctem.production_change", "passed_automatically")]


async def test_the_same_rule_from_two_techniques_is_one_change(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_env(monkeypatch, waits=True)
    first = await _propose(desk_env, SIM_X, "T1059.001")
    second = await _propose(desk_env, SIM_X, "T1105")

    assert len(desk_env.items) == 1
    assert second["deduplicated"] is True and second["joined"] is True
    assert first["decision_item_id"] == second["decision_item_id"]
    [item] = desk_env.items.values()
    assert sorted(c["technique"] for c in item["payload"]["changes"]) == ["T1059.001", "T1105"]
    assert _person_cards(desk_env) == []


async def test_two_cases_on_one_rule_are_reconciled_into_one_decision(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_env(monkeypatch, waits=True)
    x = await _propose(desk_env, SIM_X, "T1059.001")
    y = await _propose(desk_env, SIM_Y, "T1059.001", response_action="Isolate device")
    # The same gap seen again on case X replaces its entry, never a third.
    again = await _propose(desk_env, SIM_X, "T1059.001")

    assert len(desk_env.items) == 1
    assert x["case_id"] != y["case_id"] and x["decision_item_id"] == y["decision_item_id"]
    assert again["joined"] is False
    [item] = desk_env.items.values()
    assert {c["case_id"] for c in item["payload"]["changes"]} == {str(desk_env.case.id), str(desk_env.other.id)}
    assert len(item["payload"]["changes"]) == 2
    # The differing action is named on the decision.
    notes = [kw.get("note") or "" for _id, kw in desk_env.updates]
    assert any("Isolate device" in n and "Quarantine file" in n for n in notes)


async def test_without_a_rule_the_gap_keeps_the_person_card(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(desk_env, SIM_X, "T1059.001", rule_id="")
    assert len(_person_cards(desk_env)) == 1


async def _pending(case_id: object) -> list[str]:
    from app.services.ctem.decisions import gate_order as order

    return [str(p["key"]) for p in await order.pending_decisions(str(case_id), user_id="u1")]


async def test_the_rule_decision_waits_on_every_case_it_lists(
    desk_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review on #5544: the rule-keyed decision is listed on each case of its changes, never lost."""
    _gate_env(monkeypatch, waits=True)
    key = ctem_cases.production_change_rule_key(RULE)
    await _propose(desk_env, SIM_X, "T1059.001")
    assert await _pending(desk_env.case.id) == [key]
    assert await _pending(desk_env.other.id) == []

    await _propose(desk_env, SIM_Y, "T1059.001")
    assert await _pending(desk_env.case.id) == [key]
    assert await _pending(desk_env.other.id) == [key]

    [item] = desk_env.items.values()
    item["status"] = "done"
    assert await _pending(desk_env.case.id) == []


def test_the_case_read_and_the_tool_share_the_rule_prefix() -> None:
    from app.services.ctem.decisions import gate_order as order

    assert order.PRODUCTION_CHANGE_RULE_PREFIX == ctem_cases.PRODUCTION_CHANGE_RULE_PREFIX
    assert order.rule_change_cases(None) == set()
    assert order.rule_change_cases({"ctem_case_id": "a", "changes": [{"case_id": "b"}, "x", {}]}) == {"a", "b"}


def test_the_rule_key_and_the_merge_are_pure() -> None:
    assert ctem_cases.production_change_rule_key("  ") == ""
    changes, new = ctem_cases.merge_rule_changes(None, {"case_id": "a", "gap": "g1"})
    assert new and changes == [{"case_id": "a", "gap": "g1"}]
    changes, new = ctem_cases.merge_rule_changes(changes, {"case_id": "a", "gap": "g1", "response_action": "x"})
    assert not new and changes == [{"case_id": "a", "gap": "g1", "response_action": "x"}]


def test_the_desk_is_told_and_hears_the_rule_change_answer() -> None:
    prompt = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]
    assert desk.NO_RESPONSE_CHANGE_RULE in prompt
    gate = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Gate answered")
    assert desk.RULE_CHANGE_PREFIX in gate["trigger_config"]["filter"]["correlation_key"]["starts_with"]
    assert desk.RULE_CHANGE_PREFIX == ctem_cases.PRODUCTION_CHANGE_RULE_PREFIX
    assert desk.GAP_APPLY == ctem_cases.GAP_APPLY
