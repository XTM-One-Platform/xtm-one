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

"""#4380: a detection gap is keyed by asset x technique x root cause; a new simulation adds evidence."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_facts
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import detection_gap_merge as merge
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATIONS = ("exercise-1", "exercise-2", "exercise-3")


@pytest.fixture
def items(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """create_work_item deduplicating on the key as the real one does, and the notes written."""
    from app.services import work_item as work_item_module

    out = SimpleNamespace(created=[], by_key={}, notes=[])

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        if kw.get("dedupe") and key in out.by_key:
            return {"id": out.by_key[key], "deduplicated": True}
        out.created.append(kw)
        out.by_key[key] = f"item-{len(out.created)}"
        return {"id": out.by_key[key]}

    async def _update(item_id: str, **kw: Any) -> dict[str, str]:
        out.notes.append((item_id, kw.get("note")))
        return {"id": item_id}

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    return out


@pytest.fixture
def validated(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list:
        return [env.case.id] if provider == "openaev" and ref in SIMULATIONS else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, inject: str, **kw: Any) -> dict[str, Any]:
    answer = await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id=simulation,
        decision_key=f"{desk.REMEDIATION_PREFIX}{inject}:host-1",
        inject_id=inject,
        asset_id="host-1",
        **kw,
    )
    return json.loads(answer)


async def test_two_simulations_of_one_gap_file_one_item_and_one_case_gap(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    first = await _propose(
        env, "exercise-1", "inj-a", technique="T1059.001 PowerShell", root_cause="no_rule", rule_draft="r1"
    )
    second = await _propose(
        env, "exercise-2", "inj-b", technique="t1059.001", root_cause="no_rule", rule_draft="r1", evidence="missed"
    )
    third = await _propose(env, "exercise-3", "inj-c", technique="T1059.001", root_cause="no_log")

    key = f"{desk.REMEDIATION_PREFIX}{env.case.id}:host-1:T1059.001:no_rule"
    assert first["decision_key"] == second["decision_key"] == key
    assert first["decision_item_id"] == second["decision_item_id"] == "item-1"
    assert second["deduplicated"] is True and second["evidence_noted"] is True
    # Another root cause on the same pair is another fix: a second item.
    assert third["decision_item_id"] == "item-2" and "deduplicated" not in third
    assert [c["correlation_key"] for c in items.created] == [
        key,
        f"{desk.REMEDIATION_PREFIX}{env.case.id}:host-1:T1059.001:no_log",
    ]
    assert items.created[0]["payload"]["asset_id"] == "host-1"

    # The duplicate is a note on the open item naming the simulation, the inject and the evidence;
    # the unchanged rule is not repeated.
    [(noted_item, note)] = items.notes
    assert noted_item == "item-1"
    assert "exercise-2" in note and "inj-b" in note and "missed" in note and "Drafted rule" not in note

    case = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    gaps = {g["key"]: g for g in case["detection_gaps"]}
    assert set(gaps) == {"host-1:T1059.001:no_rule", "host-1:T1059.001:no_log"}
    sightings = gaps["host-1:T1059.001:no_rule"]["sightings"]
    assert [(s["simulation_id"], s["inject_id"]) for s in sightings] == [
        ("exercise-1", "inj-a"),
        ("exercise-2", "inj-b"),
    ]
    assert gaps["host-1:T1059.001:no_rule"]["decision_item_id"] == "item-1"


async def test_a_changed_rule_is_refreshed_on_the_open_item(validated: SimpleNamespace, items: SimpleNamespace) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    await _propose(env, "exercise-1", "inj-a", technique="T1003", root_cause="no_rule", rule_draft="old")
    await _propose(env, "exercise-2", "inj-b", technique="T1003", root_cause="no_rule", rule_draft="new")
    [(_, note)] = items.notes
    assert "Drafted rule refreshed" in note and "new" in note


async def test_an_answer_by_inject_finds_the_gap_it_was_seen_in(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    env = validated  # noqa: F811 (the case tools' fixture, as validated)
    await _propose(env, "exercise-1", "inj-a", technique="T1003", root_cause="no_rule")
    await _propose(env, "exercise-2", "inj-b", technique="T1003", root_cause="no_rule")
    answered = json.loads(
        await env.call(
            "record_ctem_case_detection_gap",
            action="answer",
            case_id=str(env.case.id),
            inject_id="inj-b",
            asset_id="host-1",
            outcome="done",
            # #6045: a Done on a no_rule gap names the rule read back in the EDR.
            rule_id="rule-1",
            evidence="rule-1 read back: enabled, query as approved.",
        )
    )
    assert answered["gap"]["key"] == "host-1:T1003:no_rule" and answered["gap"]["answer"]["outcome"] == "done"
    unknown = await env.call(
        "record_ctem_case_detection_gap",
        action="answer",
        case_id=str(env.case.id),
        inject_id="inj-z",
        asset_id="host-1",
        outcome="done",
    )
    assert unknown.startswith("No detection gap") and "Nothing was written" in unknown


def test_the_technique_is_normalised_into_the_key() -> None:
    assert case_facts.normalised_technique("t1059.001 PowerShell") == "T1059.001"
    assert case_facts.normalised_technique("Credential dumping: LSASS") == "credential-dumping-lsass"
    assert case_facts.detection_gap_key("host-1", "T1003 (OS credential dumping)", "no_log") == "host-1:T1003:no_log"


def test_the_desk_prompt_keys_a_gap_by_what_a_person_fixes() -> None:
    finished = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")
    assert desk.GAP_KEY_SHAPE in finished["prompt"] and "inject and asset ids" not in finished["prompt"]
    assert "deduplicated" in finished["prompt"]


# --- the upgrade merge -------------------------------------------------------------------------

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _item(n: int, key: str, *, technique: str | None = "T1059.001", root: str | None = "no_rule", **kw: Any) -> dict:
    payload = {"root_cause": root, "simulation_id": f"sim-{n}", "technique": technique}
    identity = merge.item_identity(key, payload, ["Detection gap on case: x."], None)
    return {
        "id": f"item-{n}",
        "created_at": T0 + timedelta(minutes=n),
        "correlation_key": key,
        "scope": ("u", "w", "desk", False),
        "identity": identity,
        **kw,
    }


def test_open_duplicates_merge_into_the_oldest_by_identity() -> None:
    old = f"{merge.GAP_PREFIX}inj-1:host-1"
    items = [
        _item(3, f"{merge.GAP_PREFIX}inj-3:host-1"),
        _item(1, old),
        _item(2, f"{merge.GAP_PREFIX}inj-2:host-1"),
        _item(4, f"{merge.GAP_PREFIX}inj-4:host-1", root="no_log"),
        _item(5, f"{merge.GAP_PREFIX}inj-5:host-1", technique=None),
    ]
    plans = {p["keep"]["id"]: p for p in merge.plan_item_merges(items)}
    assert set(plans) == {"item-1", "item-4"}
    # No case named: the caseless key.
    assert [d["id"] for d in plans["item-1"]["drop"]] == ["item-2", "item-3"]
    assert plans["item-1"]["key"] == f"{merge.GAP_PREFIX}host-1:T1059.001:no_rule"
    # A lone item still under the old key only takes the new key; an unreadable one is left alone.
    assert plans["item-4"]["drop"] == []
    # Idempotent: the merged item under its new key, alone, plans nothing.
    again = [_item(1, plans["item-1"]["key"])]
    assert merge.plan_item_merges(again) == []


def test_a_technique_named_only_in_the_text_is_never_guessed() -> None:
    key = f"{merge.GAP_PREFIX}inj-1:host-1"
    text = ["Detection gap. Drafted rule: detect T1059.001 then T1003. Root cause: no_rule"]
    assert merge.item_identity(key, {"root_cause": "no_rule"}, text, None) is None
    assert merge.item_identity(key, {}, text, {"technique": "T1003"}) == ("host-1", "T1003", "no_rule")


def test_configuration_items_are_never_merged() -> None:
    assert merge.item_identity(f"{merge.GAP_PREFIX}no-platform-SIEM", {"root_cause": "no_platform"}, [], None) is None


def test_old_case_events_are_rekeyed_and_follow_the_kept_item() -> None:
    case_id = uuid.uuid4()

    def ev(at: int, key: str, to: str, detail: dict[str, Any]) -> CtemCaseEvent:
        return CtemCaseEvent(
            case_id=case_id,
            actor="desk",
            kind="detection_gap",
            at=T0 + timedelta(seconds=at),
            from_value=key,
            to_value=to,
            evidence=json.dumps(detail),
        )

    events = [
        ev(0, "inj-1:host-1", "no_rule", {"technique": "T1059.001", "item_id": "item-1", "simulation_id": "s1"}),
        ev(1, "inj-2:host-1", "no_rule", {"technique": "t1059.001", "item_id": "item-2", "simulation_id": "s2"}),
        ev(2, "inj-2:host-1", "answered:done", {}),
    ]
    rekeys = merge.plan_event_rekeys(events, {"item-2": "item-1"})
    assert [(r.from_value, key, item) for r, key, item in rekeys] == [
        ("inj-1:host-1", "host-1:T1059.001:no_rule", None),
        ("inj-2:host-1", "host-1:T1059.001:no_rule", "item-1"),
        ("inj-2:host-1", "host-1:T1059.001:no_rule", None),
    ]
    for row, key, item in rekeys:
        row.from_value = key
        if item:
            row.evidence = json.dumps({**json.loads(row.evidence), "item_id": item})
    [gap] = view_of.detection_gaps_of(events)
    assert gap["decision_item_id"] == "item-1" and len(gap["sightings"]) == 2
    assert gap["answer"]["outcome"] == "done"
