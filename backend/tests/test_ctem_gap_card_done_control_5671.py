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

"""#5671: a detection gap card's "Done" names its control and scope, its title every bundled technique."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases.detection_gap_merge import gap_card_title, gap_done_effect, techniques_label
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATIONS = ("exercise-1", "exercise-2")
REMEDIATION = "Add a response action to the detection rule on the laptop. Re-test after."
DEVICE_CONTROL = "Defender custom detection response action Restrict app execution"


@pytest.fixture
def items(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """create_work_item deduplicating on the key and answering the stored item, as the real one does."""
    from app.services import work_item as work_item_module

    out = SimpleNamespace(stored={}, updates=[])

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        if kw.get("dedupe") and key in out.stored:
            return {**out.stored[key], "deduplicated": True}
        item = {
            "id": f"item-{len(out.stored) + 1}",
            "title": kw["title"],
            "payload": kw.get("payload"),
            "ask": kw.get("ask"),
            "needs_human": kw.get("needs_human"),
            "status": "blocked",
        }
        out.stored[key] = item
        return dict(item)

    async def _update(item_id: str, **kw: Any) -> dict[str, str]:
        out.updates.append((item_id, kw))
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
        decision_key=f"{desk.REMEDIATION_PREFIX}{inject}:lapt-x",
        inject_id=inject,
        asset_id="lapt-x",
        root_cause="no_response",
        remediation=REMEDIATION,
        **kw,
    )
    return json.loads(answer)


def _done(ask: dict[str, Any]) -> str:
    return next(o["effect"] for o in ask["options"] if o["key"] == "done")


async def test_a_device_scoped_control_is_named_with_its_device(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(
        validated, "exercise-1", "inj-a", technique="T1087.002", control=DEVICE_CONTROL, control_scope="lapt-x"
    )
    [card] = items.stored.values()
    done = _done(card["ask"])
    assert DEVICE_CONTROL in done and "(lapt-x)" in done and "T1087.002" in done
    assert "Confirms the fix is made; the desk then re-tests the gap." not in done and "Applies" not in done
    assert card["title"].startswith("Detection gap T1087.002 no response on case: ")


async def test_a_second_technique_updates_the_title_and_done_the_question_unchanged(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    first = await _propose(
        validated, "exercise-1", "inj-a", technique="T1087.002", control=DEVICE_CONTROL, control_scope="lapt-x"
    )
    second = await _propose(
        validated, "exercise-2", "inj-b", technique="T1041", control=DEVICE_CONTROL, control_scope="lapt-x"
    )
    assert second["deduplicated"] is True and second["decision_item_id"] == first["decision_item_id"]
    [card] = items.stored.values()
    [(item_id, update)] = items.updates
    assert item_id == card["id"]
    assert update["title"].startswith("Detection gap T1087.002 + T1041 no response on case: ")
    assert update["ask"]["question"] == card["ask"]["question"]
    done = _done(update["ask"])
    assert "T1087.002 and T1041" in done and DEVICE_CONTROL in done and "does not cover" not in done
    assert update["payload"]["techniques"] == ["T1087.002", "T1041"]


async def test_a_technique_with_another_control_is_named_as_not_covered(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(
        validated, "exercise-1", "inj-a", technique="T1087.002", control=DEVICE_CONTROL, control_scope="lapt-x"
    )
    await _propose(validated, "exercise-2", "inj-b", technique="T1041", control="Firewall rule blocking outbound POST")
    [(_, update)] = items.updates
    done = _done(update["ask"])
    assert "re-tests T1087.002." in done and "Done does not cover T1041" in done


async def test_a_later_technique_with_no_control_is_named_as_not_covered(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(
        validated, "exercise-1", "inj-a", technique="T1087.002", control=DEVICE_CONTROL, control_scope="lapt-x"
    )
    await _propose(validated, "exercise-2", "inj-b", technique="T1041")
    [(_, update)] = items.updates
    done = _done(update["ask"])
    assert "re-tests T1087.002." in done and "Done does not cover T1041: another control is needed." in done


def test_done_confirms_and_never_says_it_applies() -> None:
    done = gap_done_effect({"techniques": ["T1087.002", "T1041"], "control": DEVICE_CONTROL, "scope": "lapt-x"})
    assert done == f"Confirms {DEVICE_CONTROL} (lapt-x) is in place; the desk then re-tests T1087.002 and T1041."
    assert "Applies" not in done
    payload = {
        "techniques": ["T1087.002", "T1041"],
        "control": DEVICE_CONTROL,
        "controls": {"T1087.002": DEVICE_CONTROL, "T1041": ""},
    }
    assert gap_done_effect(payload).endswith(
        "re-tests T1087.002. Done does not cover T1041: another control is needed."
    )


def test_a_tenant_wide_control_is_stated_tenant_wide() -> None:
    done = gap_done_effect({"techniques": ["T1562.001"], "control": "Tamper Protection", "scope": "tenant"})
    assert done == "Confirms Tamper Protection (tenant-wide) is in place; the desk then re-tests T1562.001."


def test_without_a_control_the_remediation_first_sentence_is_named() -> None:
    done = gap_done_effect({"techniques": ["T1041"]}, REMEDIATION)
    assert (
        done
        == "Confirms the fix is made (add a response action to the detection rule on the laptop); the desk then re-tests T1041."
    )
    long = gap_done_effect({"techniques": ["T1041"]}, "word " * 200)
    assert len(long) <= 400 and "T1041" in long
    assert gap_done_effect({}, "") == "Confirms the fix is made; the desk then re-tests the gap."


def test_the_title_lists_the_techniques_or_counts_them_past_the_room() -> None:
    assert techniques_label(["T1087.002", "T1041"]) == "T1087.002 + T1041"
    many = [f"T10{n}.001" for n in range(10, 20)]
    assert techniques_label(many) == "T1010.001 +9"
    assert gap_card_title("Harden EDR", ["T1087.002", "T1041"], "no_response") == (
        "Detection gap T1087.002 + T1041 no response on case: Harden EDR"
    )
    assert gap_card_title("Harden EDR", "T1059.001", "no_rule") == "Detection gap T1059.001 no rule on case: Harden EDR"


async def test_control_scope_never_shadows_the_acting_user_guard(validated: SimpleNamespace) -> None:
    """Review of #5675: the tool argument is ``control_scope``; a run with no user still files nothing."""
    [schema] = [d for d in validated.defs if d.name == "record_ctem_case_detection_gap"]
    properties = schema.input_schema["properties"]
    assert "control_scope" in properties and "scope" not in properties
    _defs, call = validated.tools_for("")
    answer = await call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id="exercise-1",
        decision_key=f"{desk.REMEDIATION_PREFIX}inj-a:lapt-x",
        inject_id="inj-a",
        asset_id="lapt-x",
        root_cause="no_response",
        control=DEVICE_CONTROL,
        control_scope="lapt-x",
    )
    assert answer.startswith("No case: file today's desk item")
