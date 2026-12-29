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

"""#5206: a detection gap's decision item belongs to one CTEM case; another case files its own."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.services import detection_desk_gap_reconcile as rec
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import detection_gap_merge as merge
from app.services.ctem.decisions import gate_order as order
from tests.test_ctem_case_tools import _case, env  # noqa: F401 (env: fixture)

SIM_X, SIM_Y = "exercise-x", "exercise-y"


@pytest.fixture
def two_cases(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    """Case X (the fixture's case) validated by SIM_X, case Y by SIM_Y; items deduplicated on the key."""
    from app.services import work_item as work_item_module

    env.other = _case(title="Patch the laptop fleet")
    by_sim = {SIM_X: env.case.id, SIM_Y: env.other.id}

    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list:
        return [by_sim[ref]] if provider == "openaev" and ref in by_sim else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    cases = {env.case.id: env.case, env.other.id: env.other}
    rows = [CtemCaseIssue(case_id=env.case.id, source="opencti", external_id="vuln--1", open=True)]

    async def _get(_db: object, case_id: object, *, organization_id: object, **_options: object) -> object:
        if case_id not in cases:
            return None
        events = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.case_id == case_id]
        return cases[case_id], rows, events

    monkeypatch.setattr(store, "get_case", _get)
    env.items = {}

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        live = next((i for i in env.items.values() if i["correlation_key"] == key and i["status"] == "open"), None)
        if kw.get("dedupe") and live:
            return {"id": live["id"], "deduplicated": True}
        item_id = f"item-{len(env.items) + 1}"
        env.items[item_id] = {"id": item_id, "status": "open", "created_at": "2026-12-12T10:00:00", **kw}
        return {"id": item_id}

    async def _update(item_id: str, **_kw: Any) -> dict[str, str]:
        return {"id": item_id}

    async def _list(**kw: Any) -> list[dict[str, Any]]:
        prefix = str(kw.get("correlation_key_prefix") or "")
        return [
            i
            for i in env.items.values()
            if i["status"] == "open" and str(i["correlation_key"]).startswith(prefix) and prefix
        ]

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    monkeypatch.setattr(work_item_module, "list_work_items", _list)
    return env


async def _propose(case_env: SimpleNamespace, simulation: str, inject: str) -> dict[str, Any]:
    answer = await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id=simulation,
        decision_key=f"{desk.REMEDIATION_PREFIX}laptop-1:T1560.001:no_rule",
        inject_id=inject,
        asset_id="laptop-1",
        technique="T1560.001",
        root_cause="no_rule",
        remediation="Deploy the drafted rule.",
    )
    return json.loads(answer)


async def _pending(case_id: uuid.UUID) -> list[str]:
    return [p["work_item_id"] for p in await order.pending_decisions(str(case_id), user_id="u1")]


async def test_two_cases_with_the_same_gap_file_two_items_each_pending_on_its_own_case(
    two_cases: SimpleNamespace,
) -> None:
    env = two_cases  # noqa: F811 (the fixture, as two cases)
    x = await _propose(env, SIM_X, "inj-1")
    y = await _propose(env, SIM_Y, "inj-2")

    assert x["case_id"] == str(env.case.id) and y["case_id"] == str(env.other.id)
    assert x["decision_item_id"] == "item-1" and y["decision_item_id"] == "item-2"
    assert "deduplicated" not in y
    # #5659: the card is the fix (asset, remediation, root cause), scoped to its case.
    fix = merge.fix_fingerprint("Deploy the drafted rule.")
    assert x["decision_key"] == f"{desk.REMEDIATION_PREFIX}{env.case.id}:laptop-1:{fix}:no_rule"
    assert y["decision_key"] == f"{desk.REMEDIATION_PREFIX}{env.other.id}:laptop-1:{fix}:no_rule"
    assert [i["payload"]["ctem_case_id"] for i in env.items.values()] == [str(env.case.id), str(env.other.id)]
    # The card of case Y names case Y.
    assert "Patch the laptop fleet" in env.items["item-2"]["ask"]["context"]

    case_y = json.loads(await env.call("get_ctem_case", case_id=str(env.other.id)))
    [gap_y] = case_y["detection_gaps"]
    assert gap_y["decision_item_id"] == "item-2"
    assert await _pending(env.case.id) == ["item-1"]
    assert await _pending(env.other.id) == ["item-2"]


async def test_an_answer_on_one_case_leaves_the_other_case_open(two_cases: SimpleNamespace) -> None:
    env = two_cases  # noqa: F811 (the fixture, as two cases)
    await _propose(env, SIM_X, "inj-1")
    await _propose(env, SIM_Y, "inj-2")

    answered = json.loads(
        await env.call(
            "record_ctem_case_detection_gap",
            action="answer",
            case_id=str(env.case.id),
            inject_id="inj-1",
            asset_id="laptop-1",
            technique="T1560.001",
            root_cause="no_rule",
            outcome="accept_unmet",
        )
    )
    assert answered["gap"]["answer"]["outcome"] == "accept_unmet"
    env.items["item-1"]["status"] = "done"

    case_y = json.loads(await env.call("get_ctem_case", case_id=str(env.other.id)))
    [gap_y] = case_y["detection_gaps"]
    assert gap_y["answer"] is None
    assert await _pending(env.case.id) == []
    assert await _pending(env.other.id) == ["item-2"]


async def test_two_simulations_of_the_same_case_still_dedupe_onto_one_item(two_cases: SimpleNamespace) -> None:
    env = two_cases  # noqa: F811 (the fixture, as two cases)
    first = await _propose(env, SIM_X, "inj-1")
    again = await env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        case_id=str(env.case.id),
        decision_key=f"{desk.REMEDIATION_PREFIX}laptop-1:T1560.001:no_rule",
        inject_id="inj-3",
        asset_id="laptop-1",
        technique="T1560.001",
        root_cause="no_rule",
    )
    second = json.loads(again)
    assert second["decision_item_id"] == first["decision_item_id"] == "item-1"
    assert second["deduplicated"] is True
    assert len(env.items) == 1


# --- the desk state and the upgrade -------------------------------------------------------------

T0 = datetime(2026, 12, 12, tzinfo=UTC)
CASE_X, CASE_Y = str(uuid.uuid4()), str(uuid.uuid4())


def test_a_case_scoped_gap_key_is_valid_and_canonical() -> None:
    key = f"{desk.REMEDIATION_PREFIX}{CASE_X}:laptop-1:t1560.001:no_rule"
    assert rec.is_valid_gap_key(key)
    assert rec.gap_entry_key({"key": key}) == f"{desk.REMEDIATION_PREFIX}{CASE_X}:laptop-1:T1560.001:no_rule"
    assert not rec.is_valid_gap_key(f"{desk.REMEDIATION_PREFIX}not-a-case:laptop-1:T1560.001:no_rule")
    # An entry naming its case by field takes the case-scoped key.
    entry = {"asset_id": "laptop-1", "technique": "T1560.001", "root_cause": "no_rule", "ctem_case_id": CASE_Y}
    assert rec.gap_entry_key(entry) == f"{desk.REMEDIATION_PREFIX}{CASE_Y}:laptop-1:T1560.001:no_rule"


def test_two_cases_keep_two_open_gap_entries() -> None:
    entries = [
        {"key": f"{desk.REMEDIATION_PREFIX}{c}:laptop-1:T1560.001:no_rule", "item_id": str(uuid.uuid4())}
        for c in (CASE_X, CASE_Y)
    ]
    kept, folded = rec.normalise_open_gaps(entries)
    assert folded == 0 and len(kept) == 2


def _item(n: int, case: str, key: str | None = None) -> dict[str, Any]:
    identity = ("laptop-1", "T1560.001", "no_rule")
    return {
        "id": f"item-{n}",
        "row": SimpleNamespace(payload={"ctem_case_id": case}),
        "created_at": T0 + timedelta(minutes=n),
        "correlation_key": key or f"{merge.GAP_PREFIX}laptop-1:T1560.001:no_rule",
        "scope": ("u", "w", "desk", False),
        "case": case,
        "identity": identity,
    }


def test_the_upgrade_never_merges_two_cases_and_rekeys_each_with_its_case() -> None:
    plans = {p["keep"]["id"]: p for p in merge.plan_item_merges([_item(1, CASE_X), _item(2, CASE_Y)])}
    assert set(plans) == {"item-1", "item-2"}
    assert plans["item-1"]["drop"] == [] and plans["item-2"]["drop"] == []
    assert plans["item-1"]["key"] == merge.case_gap_item_key(CASE_X, "laptop-1:T1560.001:no_rule")
    assert plans["item-2"]["key"] == f"{merge.GAP_PREFIX}{CASE_Y}:laptop-1:T1560.001:no_rule"
    # Idempotent once re-keyed.
    assert merge.plan_item_merges([_item(1, CASE_X, plans["item-1"]["key"])]) == []


def test_a_case_whose_gap_names_another_case_s_item_gets_its_own() -> None:
    def ev(case: str, at: int, to: str, detail: dict[str, Any]) -> CtemCaseEvent:
        return CtemCaseEvent(
            case_id=uuid.UUID(case),
            actor="desk",
            kind="detection_gap",
            at=T0 + timedelta(seconds=at),
            from_value="laptop-1:T1560.001:no_rule",
            to_value=to,
            evidence=json.dumps(detail),
        )

    events = [
        ev(CASE_X, 0, "no_rule", {"item_id": "item-1"}),
        ev(CASE_Y, 1, "no_rule", {"item_id": "item-1"}),
    ]
    splits = merge.plan_case_splits(events, {"item-1": _item(1, CASE_X)})
    [split] = splits
    assert split["case_id"] == CASE_Y and split["source"]["id"] == "item-1"
    assert split["key"] == f"{merge.GAP_PREFIX}{CASE_Y}:laptop-1:T1560.001:no_rule"
    assert [e.case_id for e in split["events"]] == [uuid.UUID(CASE_Y)]
    # A caseless item is never split.
    assert merge.plan_case_splits(events, {"item-1": _item(1, "")}) == []
    # A closed case waits on no decision: no card.
    assert merge.plan_case_splits(events, {"item-1": _item(1, CASE_X)}, closed_cases={CASE_Y.upper()}) == []
    # A gap the case already answered: no card.
    answered = [*events, ev(CASE_Y, 2, "answered:done", {})]
    assert merge.plan_case_splits(answered, {"item-1": _item(1, CASE_X)}) == []
    # Proposed again after the answer: the case waits again, it gets its card.
    again = [*answered, ev(CASE_Y, 3, "no_rule", {"item_id": "item-1"})]
    [split] = merge.plan_case_splits(again, {"item-1": _item(1, CASE_X)})
    assert split["case_id"] == CASE_Y and len(split["events"]) == 2
