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

"""#6052: a no_response gap fixed by an endpoint prevention control is one production change, never a person card."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services import work_item_case_decision_fold as fold
from app.services.builtin_tools import ctem_cases
from tests.test_ctem_case_tools import AGENT, env  # noqa: F401 (env: fixture)
from tests.test_detection_desk_no_response_production_change_5530 import (  # noqa: F401 (desk_env: fixture)
    PERSON_QUESTION,
    SIM_X,
    SIM_Y,
    _gate_env,
    _pending,
    desk_env,
)

INDICATOR = {
    "kind": "indicator",
    "values": ["tunnel.example.net", "relay.example.org"],
    "action": "Block",
    "scope": "all devices",
    "expiration": "90 days",
    "rollback": "delete the indicator by id",
}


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
        "remediation": "The detection fired; block the tunnel hosts with network protection.",
        "prevention_change": INDICATOR,
        **kw,
    }
    answer = await case_env.call("record_ctem_case_detection_gap", **args)
    try:
        parsed: dict[str, Any] = json.loads(answer)
    except ValueError:
        return {"text": answer}
    return parsed


def _person_cards(case_env: SimpleNamespace) -> list[dict[str, Any]]:
    return [i for i in case_env.items.values() if (i.get("ask") or {}).get("question") == PERSON_QUESTION]


async def test_an_indicator_files_one_production_change_decision_not_a_person_card(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    answer = await _propose(desk_env, SIM_X, "T1572")

    assert _person_cards(desk_env) == []
    [item] = desk_env.items.values()
    key = ctem_cases.production_change_control_key(INDICATOR)
    assert item["correlation_key"] == key
    assert key.startswith(ctem_cases.PRODUCTION_CHANGE_CONTROL_PREFIX + "indicator:")
    assert key.startswith(desk.CONTROL_CHANGE_PREFIX)
    assert item["needs_human"] is True and item["owner_agent_id"] == AGENT
    ask = item["ask"]
    assert [o["key"] for o in ask["options"]] == ["apply", "accept_unmet", "declined"]
    assert ask["recommendation"] == "apply"
    assert "delete the indicator by id" in ask["options"][0]["effect"]
    assert "tunnel.example.net" in ask["question"] and "Block" in ask["question"]
    payload = item["payload"]
    assert payload["gate"] == "ctem.production_change"
    assert payload["prevention_change"]["values"] == INDICATOR["values"]
    assert [c["technique"] for c in payload["changes"]] == ["T1572"]
    assert answer["gate"] == "ctem.production_change" and answer["decision_item_id"] == item["id"]
    [event] = [r for r in desk_env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "detection_gap"]
    evidence = json.loads(event.evidence or "{}")
    assert evidence["item_id"] == item["id"] and evidence["prevention_change"]["kind"] == "indicator"


async def test_a_gate_that_does_not_wait_says_apply_now(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=False)
    answer = await _propose(desk_env, SIM_X, "T1572")

    assert desk_env.items == {}
    assert answer["apply_now"] is True and answer["decision_item_id"] is None
    gates = [r for r in desk_env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in gates] == [("ctem.production_change", "passed_automatically")]


async def test_a_second_case_needing_the_same_indicator_joins_the_decision(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    x = await _propose(desk_env, SIM_X, "T1572")
    # The same values in another order and case are the same control.
    y = await _propose(desk_env, SIM_Y, "T1041", prevention_change={**INDICATOR, "values": INDICATOR["values"][::-1]})

    assert len(desk_env.items) == 1
    assert x["decision_item_id"] == y["decision_item_id"] and y["joined"] is True
    [item] = desk_env.items.values()
    assert {c["case_id"] for c in item["payload"]["changes"]} == {str(desk_env.case.id), str(desk_env.other.id)}
    key = item["correlation_key"]
    assert await _pending(desk_env.case.id) == [key]
    assert await _pending(desk_env.other.id) == [key]


async def test_done_on_a_control_gap_waits_for_its_read_back(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(desk_env, SIM_X, "T1572")
    base = {
        "action": "answer",
        "outcome": "done",
        "validation_provider": "openaev",
        "simulation_id": SIM_X,
        "inject_id": "inj-T1572",
        "asset_id": "host-1",
        "technique": "T1572",
        "root_cause": "no_response",
    }
    refused = await desk_env.call("record_ctem_case_detection_gap", **base)
    assert "prevention control" in refused and "Nothing was written" in refused
    done = await desk_env.call(
        "record_ctem_case_detection_gap",
        **base,
        rule_id="indicator-42",
        evidence="indicator exists, action Block, all devices",
    )
    assert "Nothing was written" not in done


async def test_without_a_prevention_change_or_a_rule_the_person_card_stays(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    await _propose(desk_env, SIM_X, "T1572", prevention_change=None)
    assert len(_person_cards(desk_env)) == 1


async def test_a_malformed_or_misplaced_prevention_change_writes_nothing(
    desk_env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gate_env(monkeypatch, waits=True)
    bad = await _propose(desk_env, SIM_X, "T1572", prevention_change={"kind": "kill_process", "values": ["x"]})
    assert "prevention_change.kind" in bad["text"] and "Nothing was written" in bad["text"]
    wrong = await _propose(desk_env, SIM_X, "T1572", root_cause="no_rule", missing=["detection"])
    assert "no_response gap only" in wrong["text"]
    assert desk_env.items == {}


def test_the_control_key_and_texts_are_pure() -> None:
    norm, why = ctem_cases.normalize_prevention_change({"kind": "attack_surface_rule", "values": "rule-guid-1"})
    assert why == "" and norm == {"kind": "attack_surface_rule", "values": ["rule-guid-1"], "action": "Block"}
    assert ctem_cases.normalize_prevention_change(None) == (None, "")
    assert ctem_cases.normalize_prevention_change({"kind": "attack_surface_rule", "values": []})[0] is None
    assert ctem_cases.production_change_control_key({"kind": "nope", "values": ["a"]}) == ""
    one = ctem_cases.production_change_control_key(INDICATOR)
    other = ctem_cases.production_change_control_key({**INDICATOR, "scope": "servers"})
    assert one != other
    question, title = ctem_cases.control_change_texts(norm or {}, "Harden laptops")
    assert question.startswith("Apply the attack surface rule (Block)")
    assert len(title) <= 200


def test_the_desk_is_told_and_hears_the_control_change_answer() -> None:
    prompt = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]
    assert desk.NO_RESPONSE_CONTROL_RULE in prompt
    gate = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Gate answered")
    assert desk.CONTROL_CHANGE_PREFIX in gate["trigger_config"]["filter"]["correlation_key"]["starts_with"]
    assert "read it back" in gate["prompt"] and desk.CONTROL_CHANGE_PREFIX in gate["prompt"]
    assert desk.CONTROL_CHANGE_PREFIX == ctem_cases.PRODUCTION_CHANGE_CONTROL_PREFIX == fold.CONTROL_CHANGE_PREFIX


def test_a_control_decision_serves_the_cases_it_lists() -> None:
    case = uuid.uuid4()
    key = ctem_cases.production_change_control_key(INDICATOR)
    assert fold.decision_serves_case(key, {"changes": [{"case_id": str(case)}]}, case)
    assert not fold.decision_serves_case(key, {"changes": [{"case_id": "other"}]}, case)


# -- #5611 re-file path (PostgreSQL) ----------------------------------------------------------------


@pytest.mark.integration
async def test_a_folded_control_change_is_refiled_as_its_production_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services import work_item as wi
    from tests.test_case_decision_folded_refile_5611 import WRITER, _database, _decision, _world
    from tests.work_item_owner import owner_of

    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        host = await _decision(world, f"ctem:remediation:{world['case']}", {"ctem_case_id": str(world["case"])})
        gap_key = f"openaev:detection-desk:gap:{world['asset']}:T1204.001:no_response"
        prevention = {
            "kind": "attack_surface_rule",
            "values": ["block-obfuscated-scripts"],
            "rollback": "set the rule to audit",
        }
        card = await wi.create_work_item(
            user_id=str(world["user"].id),
            title="Detection gap T1204.001 no_response",
            description="Root cause: no_response. Block potentially obfuscated scripts with an ASR rule.",
            correlation_key=gap_key,
            payload={
                "ctem_case_id": str(world["case"]),
                "asset_id": str(world["asset"]),
                "technique": "T1204.001",
                "root_cause": "no_response",
                "missing": ["prevention"],
                "prevention_change": prevention,
            },
            owner_agent_id=owner_of(world["user"].id),
            needs_human=True,
            ask={
                "question": PERSON_QUESTION,
                "options": [{"key": "done", "label": "Done"}, {"key": "declined", "label": "Declined"}],
                "recommendation": "done",
                "context": "A detection gap of the case.",
            },
            writer=WRITER,
        )
        assert card["folded_into"] == host["id"]

        async with sessions() as session:
            stored = await session.get(WorkItem, uuid.UUID(host["id"]))
            assert stored is not None
            stored.payload = {**(stored.payload or {}), "answer": {"option": "A", "label": "Apply"}}
            await session.commit()
        await wi.complete_work_item(host["id"], user_id=str(world["user"].id), result="applied", writer=WRITER)

        control_key = ctem_cases.production_change_control_key(prevention)
        async with sessions() as session:
            rows = (
                (await session.execute(select(WorkItem).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES))))
                .scalars()
                .all()
            )
        keys = {str(r.correlation_key) for r in rows}
        assert gap_key not in keys, "a folded endpoint-control change never comes back as a person gap card"
        [decision] = [r for r in rows if r.correlation_key == control_key]
        assert decision.needs_human is True
        assert (decision.ask or {}).get("recommendation") == "apply"
        assert (decision.payload or {})["prevention_change"]["kind"] == "attack_surface_rule"
        assert (decision.payload or {})[fold.REFILED_FROM_KEY] == host["id"]
        assert [c["technique"] for c in (decision.payload or {})["changes"]] == ["T1204.001"]
