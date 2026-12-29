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

"""#5659: a collector miss is never a person's card; a gap card is one fix, a later simulation evidence."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import detection_gap_merge as merge
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATIONS = ("exercise-1", "exercise-2")
TECHNIQUES = ("T1059.001", "T1003.001", "T1547.001")


@pytest.fixture
def items(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """create_work_item deduplicating on the key as the real one does, and the notes written."""
    from app.services import work_item as work_item_module

    out = SimpleNamespace(created=[], by_key={}, notes=[], payloads={})

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        if kw.get("dedupe") and key in out.by_key:
            item_id = out.by_key[key]
            return {"id": item_id, "deduplicated": True, "payload": dict(out.payloads[item_id])}
        out.created.append(kw)
        item_id = out.by_key[key] = f"item-{len(out.created)}"
        out.payloads[item_id] = dict(kw["payload"])
        return {"id": item_id}

    async def _update(item_id: str, **kw: Any) -> dict[str, str]:
        out.notes.append((item_id, kw.get("note"), kw.get("payload")))
        if kw.get("payload") is not None:
            out.payloads[item_id] = dict(kw["payload"])
        return {"id": item_id}

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    return out


@pytest.fixture
def validated(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list[object]:
        return [env.case.id] if provider == "openaev" and ref in SIMULATIONS else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, inject: str, **kw: Any) -> str:
    answer: str = await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id=simulation,
        decision_key=f"{desk.REMEDIATION_PREFIX}{inject}:host-1",
        inject_id=inject,
        asset_id="host-1",
        **kw,
    )
    return answer


async def test_matching_defects_proven_by_a_direct_read_file_no_card(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    """4 injects, the collector scored 1 detected and 3 matching_defect; the platform holds the 3 alerts."""
    case_env = validated
    for n, technique in enumerate(TECHNIQUES, start=2):
        answer = json.loads(
            await _propose(
                case_env,
                "exercise-1",
                f"inj-{n}",
                technique=technique,
                root_cause="matching_defect",
                remediation="The collector did not match the alert to the inject.",
                evidence=f"edr alert al-{n}; collector 1/4",
            )
        )
        assert answer["recorded"] == "product_defect" and answer["decision_item_id"] is None
        assert answer["detected"] is True and answer["detected_by"] == f"edr alert al-{n}"
    # No person card at all.
    assert items.created == []

    case = json.loads(await case_env.call("get_ctem_case", case_id=str(case_env.case.id)))
    coverage = case["detection_coverage"]
    assert (coverage["detected"], coverage["total"]) == (4, 4)
    assert coverage["collector_detected"] == 1 and coverage["direct_detected"] == 3
    assert coverage["direct_sources"] == ["edr alert al-2", "edr alert al-3", "edr alert al-4"]
    assert "direct" in coverage["source"]
    [defect] = case["product_defects"]
    assert defect["root_cause"] == "matching_defect" and defect["simulation_id"] == "exercise-1"
    assert defect["techniques"] == list(TECHNIQUES)
    assert defect["injects"] == ["inj-2", "inj-3", "inj-4"]
    # A product defect never counts as an undetected technique of the case header.
    assert view_of.open_detection_gap_count(case["detection_gaps"]) == 0


async def test_a_collector_miss_without_a_direct_read_is_refused(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    for cause in ("matching_defect", "broken_collector"):
        refused = await _propose(validated, "exercise-1", "inj-2", technique="T1003", root_cause=cause)
        assert "evidence" in refused and "no_rule or no_log" in refused and "Nothing was written" in refused
    assert items.created == []


async def test_three_techniques_of_one_fix_are_one_card_and_a_later_simulation_adds_evidence(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    case_env = validated
    remediation = "Forward the Sysmon process creation events of host-1 to the SIEM."
    first = [
        json.loads(
            await _propose(
                case_env, "exercise-1", f"inj-{n}", technique=technique, root_cause="no_log", remediation=remediation
            )
        )
        for n, technique in enumerate(TECHNIQUES)
    ]
    assert len(items.created) == 1
    assert {a["decision_item_id"] for a in first} == {"item-1"}
    key = items.created[0]["correlation_key"]
    fix = merge.fix_fingerprint(remediation)
    assert key == f"{desk.REMEDIATION_PREFIX}{case_env.case.id}:host-1:{fix}:no_log"
    assert items.created[0]["payload"]["fix"] == fix
    # The second and third techniques were added to the one card.
    assert items.payloads["item-1"]["techniques"] == list(TECHNIQUES)
    assert items.payloads["item-1"]["injects"] == ["inj-0", "inj-1", "inj-2"]

    before = len(items.notes)
    later = json.loads(
        await _propose(
            case_env,
            "exercise-2",
            "inj-9",
            technique="T1059.001",
            root_cause="no_log",
            remediation=" forward the sysmon process creation events of host-1   to the SIEM.",
            evidence="missed again",
        )
    )
    assert later["deduplicated"] is True and later["decision_item_id"] == "item-1"
    assert len(items.created) == 1 and len(items.notes) == before + 1
    assert "exercise-2" in items.notes[-1][1] and "missed again" in items.notes[-1][1]

    # Another remediation is another fix: its own card.
    await _propose(case_env, "exercise-2", "inj-8", technique="T1003", root_cause="no_log", remediation="Other fix.")
    assert len(items.created) == 2


def test_the_desk_prompt_says_a_collector_miss_is_never_a_card() -> None:
    finished = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")
    assert desk.PRODUCT_DEFECT_RULE in finished["prompt"] and "collector 1/4" in finished["prompt"]


# --- repair at upgrade ---------------------------------------------------------------------------


def test_the_collector_score_is_read_or_left_out() -> None:
    assert view_of.parse_collector_score("edr alert 42; collector 1/4") == ((1, 4), "edr alert 42")
    assert view_of.parse_collector_score("siem hit a/b (Collector 0 / 3)") == ((0, 3), "siem hit a/b")
    assert view_of.parse_collector_score("edr alert 42") == (None, "edr alert 42")
    for bad in ("x; collector 5/4", "x; collector 1/0"):
        assert view_of.parse_collector_score(bad) == (None, "x")
