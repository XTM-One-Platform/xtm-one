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

"""#6542: a detection gap card shows the current drafted rule, never the first one after a refresh."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.cases import cases_store as store
from app.services.decision_artifacts import decision_artifacts
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

OLD_RULE = 'DeviceProcessEvents\n| where FileName =~ "powershell.exe"'
NEW_RULE = f'{OLD_RULE}\n|   where ProcessCommandLine has "-enc"'
OTHER_RULE = "DeviceNetworkEvents\n| where RemotePort == 445"
REMEDIATION = "Deploy the detection on the laptop."


@pytest.fixture
def items(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A work item store: dedupe on the key, a write refused when the item moved since the read."""
    from app.services import work_item as work_item_module

    out = SimpleNamespace(stored={}, after_read=None, refused=0)

    def _touch(item: dict[str, Any]) -> None:
        item["revision"] += 1
        item["updated_at"] = f"2026-12-23T08:00:00.{item['revision']:06d}+00:00"

    def answer(item: dict[str, Any], option: str = "done") -> None:
        """What answer_work_item leaves: the answer in the payload, the card cleared, back in the queue."""
        item.update(needs_human=None, ask=None, status="open")
        item["payload"] = {**item["payload"], "answer": {"option": option}}
        _touch(item)

    async def _create(**kw: Any) -> dict[str, Any]:
        found = next((i for i in out.stored.values() if i["correlation_key"] == kw["correlation_key"]), None)
        if kw.get("dedupe") and found is not None:
            read = {**found, "deduplicated": True}
            if out.after_read is not None:
                out.after_read(found)
            return read
        item = {
            "id": f"item-{len(out.stored) + 1}",
            **{k: kw.get(k) for k in ("title", "description", "payload", "ask", "needs_human", "correlation_key")},
            "status": "blocked",
            "revision": 0,
        }
        _touch(item)
        out.stored[item["id"]] = item
        return dict(item)

    async def _update(item_id: str, **kw: Any) -> dict[str, Any]:
        item = out.stored[item_id]
        if kw.get("expect_updated_at") not in (None, item["updated_at"]):
            out.refused += 1
            raise work_item_module.WorkItemMovedError("changed since your read")
        item["description"] = f"{kw['note']}\n\n{item['description']}"
        item.update({k: kw[k] for k in ("payload", "title", "ask") if kw.get(k) is not None})
        _touch(item)
        return dict(item)

    async def _get(item_id: str, **_kw: Any) -> dict[str, Any]:
        return dict(out.stored[item_id])

    out.answer = answer
    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    monkeypatch.setattr(work_item_module, "get_work_item", _get)
    return out


@pytest.fixture
def validated(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def _for_ref(_db: object, **_kw: object) -> list[Any]:
        return [env.case.id]

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, rule: str, **kw: Any) -> dict[str, Any]:
    call = {"technique": "T1059.001", "rule_language": "kql", "remediation": REMEDIATION, **kw}
    answer = await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id=simulation,
        decision_key=f"{desk.REMEDIATION_PREFIX}{simulation}:host-1",
        inject_id=f"inject-of-{simulation}",
        asset_id="host-1",
        root_cause="no_rule",
        rule_draft=rule,
        **call,
    )
    return dict(json.loads(answer))


def _shown(item: dict[str, Any]) -> list[tuple[str | None, str]]:
    found = decision_artifacts(item["payload"], title=item["title"], description=item["description"])
    return [(a["technique"], a["code"]) for a in found]


async def _case_gap(case_env: SimpleNamespace, technique: str = "T1059.001") -> dict[str, Any]:
    case = json.loads(await case_env.call("get_ctem_case", case_id=str(case_env.case.id)))
    return next(g for g in case["detection_gaps"] if g["key"] == f"host-1:{technique}:no_rule")


async def test_a_filed_gap_carries_its_rule_and_language_in_the_payload(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    [card] = items.stored.values()
    assert (card["payload"]["rule_draft"], card["payload"]["rule_language"]) == (OLD_RULE, "kql")
    assert _shown(card) == [("T1059.001", OLD_RULE)]
    gap = await _case_gap(validated)
    assert (gap["rule_draft"], gap["rule_language"]) == (OLD_RULE, "kql")


async def test_a_changed_draft_replaces_the_rule_of_the_waiting_card(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    again = await _propose(validated, "sim-2", NEW_RULE, rule_language="")
    [card] = items.stored.values()
    assert again["deduplicated"] is True and again["evidence_noted"] is True
    # The language the gap had is kept when the new draft names none, on the card as on the case.
    assert (card["payload"]["rule_draft"], card["payload"]["rule_language"]) == (NEW_RULE, "kql")
    assert _shown(card) == [("T1059.001", NEW_RULE)]
    gap = await _case_gap(validated)
    assert (gap["rule_draft"], gap["rule_language"]) == (NEW_RULE, "kql")
    assert "Drafted rule refreshed" in card["description"]


async def test_the_same_draft_changes_no_rule_field(validated: SimpleNamespace, items: SimpleNamespace) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    await _propose(validated, "sim-2", OLD_RULE)
    [card] = items.stored.values()
    assert (card["payload"]["rule_draft"], card["payload"]["rule_language"]) == (OLD_RULE, "kql")
    assert "rule_drafts" not in card["payload"]
    assert "sim-2" in card["description"] and "Drafted rule refreshed" not in card["description"]


async def test_after_the_answer_the_approved_rule_never_changes(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    [card] = items.stored.values()
    items.answer(card)
    await _propose(validated, "sim-2", NEW_RULE)
    # Another technique of the same fix brings its rule after the answer: not approved either.
    await _propose(validated, "sim-3", OTHER_RULE, technique="T1021.002")
    assert card["payload"]["rule_draft"] == OLD_RULE and "rule_drafts" not in card["payload"]
    assert card["payload"]["answer"] == {"option": "done"}
    assert "Drafted rule refreshed" not in card["description"]
    assert "Rule drafted after the answer, not the one the person answered on (kql):" in card["description"]


async def test_an_answer_landing_before_the_refresh_is_written_keeps_the_approved_rule(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    [card] = items.stored.values()
    items.after_read = items.answer
    again = await _propose(validated, "sim-2", NEW_RULE)
    assert items.refused == 1 and again["evidence_noted"] is True
    assert card["payload"]["rule_draft"] == OLD_RULE
    # The stale write would also have dropped the answer and put the card back.
    assert card["payload"]["answer"] == {"option": "done"} and card["ask"] is None
    assert "sim-2" in card["description"]


async def test_an_item_filed_before_the_fix_shows_its_description_rule_then_the_refreshed_one(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    [card] = items.stored.values()
    card["payload"] = {k: v for k, v in card["payload"].items() if k not in ("rule_draft", "rule_language")}
    assert _shown(card) == [("T1059.001", OLD_RULE)]
    await _propose(validated, "sim-2", NEW_RULE, rule_language="")
    assert _shown(card) == [("T1059.001", NEW_RULE)] and card["payload"]["rule_language"] == "kql"


async def test_a_grouped_card_shows_each_technique_rule_and_replaces_only_its_own(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "sim-1", OLD_RULE)
    await _propose(validated, "sim-1", OTHER_RULE, technique="T1021.002")
    # A third technique with the rule already shown: kept as its own, shown once.
    await _propose(validated, "sim-1", OLD_RULE, technique="T1003")
    [card] = items.stored.values()
    assert card["payload"]["rule_draft"] == OLD_RULE
    assert _shown(card) == [("T1059.001", OLD_RULE), ("T1021.002", OTHER_RULE)]
    assert (await _case_gap(validated, "T1021.002"))["rule_draft"] == OTHER_RULE

    # The second technique's refresh leaves the first alone, and the other way round.
    await _propose(validated, "sim-2", f"{OTHER_RULE} // v2", technique="T1021.002")
    assert _shown(card) == [("T1059.001", OLD_RULE), ("T1021.002", f"{OTHER_RULE} // v2")]
    await _propose(validated, "sim-3", NEW_RULE)
    assert _shown(card) == [
        ("T1059.001", NEW_RULE),
        ("T1021.002", f"{OTHER_RULE} // v2"),
        # The third technique's current rule is still the text the first one left.
        ("T1003", OLD_RULE),
    ]


def test_a_folded_card_keeps_its_long_rules_and_the_rest_of_its_payload() -> None:
    """The rule now sits in the payload: it never pushes the card's control past the artefact's cap."""
    long_rule = "x" * (fold.ARTEFACT_PAYLOAD_CAP + 1)
    other = {"technique": "T1021.002", "rule_draft": OTHER_RULE, "rule_language": "kql"}
    payload = {
        "technique": "T1059.001",
        "root_cause": "no_rule",
        "control": "Custom detection",
        "rule_draft": long_rule,
        "rule_drafts": [other],
    }
    entry = fold.folded_artefact("gap:k", payload, "Gap", "text")
    assert entry["rule_draft"] == long_rule and entry["rule_drafts"] == [other]
    assert entry[fold.ARTEFACT_PAYLOAD_FIELD]["control"] == "Custom detection"
    shown = decision_artifacts({fold.FOLDED_ARTEFACTS_KEY: [entry]})
    assert [(a["key"], a["technique"], a["code"]) for a in shown] == [
        ("gap:k", "T1059.001", long_rule),
        ("gap:k", "T1021.002", OTHER_RULE),
    ]
