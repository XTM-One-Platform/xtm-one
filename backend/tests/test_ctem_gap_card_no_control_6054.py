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

"""#6054: a no_response gap card with no drafted control never recommends Done nor confirms the gap label."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases.detection_gap_merge import (
    UNDRAFTED_DONE_EFFECT,
    corrected_gap_ask,
    drafted_control,
    gap_done_effect,
    gap_recommendation,
)
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)

SIMULATION = "exercise-6054"
GAP_LABEL = "Prevention for local account discovery (Defender rule 773 detects it)"
REMEDIATION = "No response action is proposed: whoami.exe is a signed system binary. Accept the gap."
REAL_CONTROL = "Defender network protection in block mode via Intune"
UNDRAFTED = "No applicable response action: whoami.exe is a signed system binary. Accept the gap."


@pytest.fixture
def items(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from app.services import work_item as work_item_module

    out = SimpleNamespace(stored={})

    async def _create(**kw: Any) -> dict[str, Any]:
        key = kw["correlation_key"]
        if kw.get("dedupe") and key in out.stored:
            return {**out.stored[key], "deduplicated": True}
        item = {
            "id": f"item-{len(out.stored) + 1}",
            "title": kw["title"],
            "payload": kw.get("payload"),
            "ask": kw.get("ask"),
        }
        out.stored[key] = item
        return dict(item)

    async def _update(item_id: str, **_kw: Any) -> dict[str, str]:
        return {"id": item_id}

    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    monkeypatch.setattr(work_item_module, "update_work_item", _update)
    return out


@pytest.fixture
def validated(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def _for_ref(
        _db: object, *, organization_id: object, provider: str, ref: str, limit: int = 5, **_kw: object
    ) -> list[object]:
        return [env.case.id] if provider == "openaev" and ref == SIMULATION else []

    monkeypatch.setattr(store, "case_ids_for_validation_ref", _for_ref)
    return env


async def _propose(case_env: SimpleNamespace, inject: str, **kw: Any) -> dict[str, Any]:
    args = {
        "action": "propose",
        "validation_provider": "openaev",
        "simulation_id": SIMULATION,
        "decision_key": f"{desk.REMEDIATION_PREFIX}{inject}:lapt-x",
        "inject_id": inject,
        "asset_id": "lapt-x",
        "technique": "T1033",
        "root_cause": "no_response",
        "remediation": REMEDIATION,
        **kw,
    }
    answer: dict[str, Any] = json.loads(await case_env.call("record_ctem_case_detection_gap", **args))
    return answer


def _done(ask: dict[str, Any]) -> str:
    return str(next(o["effect"] for o in ask["options"] if o["key"] == "done"))


def test_the_gap_label_is_not_a_drafted_control() -> None:
    assert drafted_control(GAP_LABEL) == ""
    assert drafted_control("Detection for certutil decoding (rule 724 detects it)") == ""
    assert drafted_control(REAL_CONTROL) == REAL_CONTROL
    assert drafted_control(None) == "" and drafted_control("  ") == ""


def test_no_response_without_a_control_never_recommends_done() -> None:
    keys = ["done", "accept_unmet", "declined"]
    assert gap_recommendation("no_response", GAP_LABEL, "", keys) == "accept_unmet"
    assert gap_recommendation("no_response", None, "done", keys) == "accept_unmet"
    assert gap_recommendation("no_response", None, "done", ["done", "declined"]) == "declined"
    assert gap_recommendation("no_response", None, "declined", keys) == "declined"
    # A drafted control, or another root cause, keeps the desk's recommendation (Done by default).
    assert gap_recommendation("no_response", REAL_CONTROL, "", keys) == "done"
    assert gap_recommendation("no_rule", None, "", keys) == "done"


def test_done_never_confirms_the_gap_label_is_in_place() -> None:
    done = gap_done_effect({"techniques": ["T1033"], "control": GAP_LABEL}, REMEDIATION)
    assert "is in place" not in done and GAP_LABEL not in done
    assert done.startswith("Confirms the fix is made")


async def test_the_card_recommends_accept_unmet_and_done_drops_the_label(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "inj-a", control=GAP_LABEL, missing=["prevention"], recommendation="")
    [card] = items.stored.values()
    assert card["ask"]["recommendation"] == "accept_unmet"
    # #6099: the directly filed card offers no Done, as the re-filed one.
    assert [o["key"] for o in card["ask"]["options"]] == ["accept_unmet", "declined"]
    assert all(GAP_LABEL not in str(o["effect"]) for o in card["ask"]["options"])


async def test_a_directly_filed_undrafted_card_never_confirms_a_fix_is_made(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    """#6099 (20:10 sighting): control null, controls values empty, remediation with no action."""
    await _propose(validated, "inj-c", remediation=UNDRAFTED, missing=["prevention"])
    [card] = items.stored.values()
    assert card["payload"]["controls"] == {"T1033": ""}
    assert all("Confirms the fix is made" not in str(o["effect"]) for o in card["ask"]["options"])
    assert [o["key"] for o in card["ask"]["options"]] == ["accept_unmet", "declined"]
    assert card["ask"]["recommendation"] == "accept_unmet"


async def test_a_directly_filed_undrafted_card_with_two_options_keeps_an_honest_done(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    """#6099: no missing control named, so Done stays to keep two options, its effect drafted-nothing."""
    await _propose(validated, "inj-d", remediation=UNDRAFTED)
    [card] = items.stored.values()
    assert [o["key"] for o in card["ask"]["options"]] == ["done", "declined"]
    assert all("Confirms the fix is made" not in str(o["effect"]) for o in card["ask"]["options"])
    assert _done(card["ask"]) == UNDRAFTED_DONE_EFFECT
    assert card["ask"]["recommendation"] == "declined"


async def test_a_real_control_still_names_its_scope_and_recommends_done(
    validated: SimpleNamespace, items: SimpleNamespace
) -> None:
    await _propose(validated, "inj-b", control=REAL_CONTROL, control_scope="tenant", missing=["prevention"])
    [card] = items.stored.values()
    assert card["ask"]["recommendation"] == "done"
    assert f"Confirms {REAL_CONTROL} (tenant-wide) is in place" in _done(card["ask"])


def _filed_ask() -> dict[str, Any]:
    """The ask a card of the bug filed: Done confirming the gap label, recommended."""
    return {
        "question": "Add a prevention or response action to the existing detection?",
        "context": "A detection gap of the case.",
        "options": [
            {
                "key": "done",
                "label": "Done",
                "effect": f"Confirms {GAP_LABEL} is in place; the desk then re-tests T1033.",
            },
            {"key": "accept_unmet", "label": "Accept as residual risk", "effect": "Accept the missing prevention."},
            {"key": "declined", "label": "Declined", "effect": "The gap stays open on the case, recorded."},
        ],
        "recommendation": "done",
    }


def test_a_kept_ask_is_corrected_and_a_real_one_is_kept() -> None:
    payload = {"techniques": ["T1033"], "control": GAP_LABEL, "remediation": REMEDIATION}
    fixed = corrected_gap_ask(_filed_ask(), payload, "no_response")
    # #6099: no fix is drafted, so the kept ask offers no Done at all.
    assert fixed["recommendation"] == "accept_unmet"
    assert [o["key"] for o in fixed["options"]] == ["accept_unmet", "declined"]
    real = {**payload, "control": REAL_CONTROL}
    assert corrected_gap_ask(_filed_ask(), real, "no_response") == _filed_ask()
    assert corrected_gap_ask(_filed_ask(), payload, "no_rule") == _filed_ask()


def test_two_refiled_siblings_of_one_fix_both_get_the_corrected_recommendation() -> None:
    """Review comment on #6054: one fix key, one card per technique on the re-file path (#5611, #5741)."""
    decision = SimpleNamespace(id=uuid.uuid4(), title="Remediation")
    asks = []
    for technique in ("T1033", "T1087.001"):
        payload = {
            "techniques": [technique],
            "control": GAP_LABEL,
            "remediation": REMEDIATION,
            "missing": ["prevention"],
        }
        entry = fold.folded_artefact(
            f"gap:{technique}",
            {**payload, "technique": technique, "root_cause": "no_response"},
            "Gap",
            "D",
            _filed_ask(),
        )
        asks.append(fold._refiled_ask(entry, decision, "answered [A]"))
    for ask in asks:
        assert ask["recommendation"] == "accept_unmet"
        assert all(o["key"] != "done" for o in ask["options"])
