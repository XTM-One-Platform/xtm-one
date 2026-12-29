# SPDX-License-Identifier: Apache-2.0

"""A payload-content execution fault is repaired by the loop, an executor fault routes to a named target (#5724).

The Detection validation desk used to file every execution failure with ``route``
recommended, whose effect named no owner, even when the trace showed a fault in the
payload's own content (a run-as account the asset cannot map, a fixed port already in
use) and the desk had already written the fix. The card is now shaped by what failed
(``fault_card_at_create``): a payload fault offers ``repair_payload``, recommended, with
the drafted change in its context; an executor fault keeps ``route`` only when it names
the injector in words.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services.ctem.core import card_leads
from app.services.ctem.validation import execution_failure_link as link

INJECTOR = "injector-implant"
# A fixed id: a random one in a parametrize id makes pytest-xdist workers collect different tests.
CASE = "3c2dcc16-1600-437e-ac53-847387945e39"
KEY = f"{desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}"
NOW = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
CHANGE = "Run the scheduled task as SYSTEM instead of the current user (schtasks /ru SYSTEM)."


def _card(recommendation: str, *keys: str) -> dict[str, Any]:
    labels = {
        "route": ("Send the repair to its owner", "The owner repairs it."),
        "fixed": ("Fixed", "The re-run runs."),
        "accept": ("Accept", "The re-run leaves out the failed steps."),
        "accept_injector": ("Accept the injector", "The re-run leaves out the injector."),
        "repair_payload": ("Apply the fix", "The desk applies the change."),
    }
    return {
        "question": "The scheduled task did not run on the asset: what next?",
        "context": "The inject ended ERROR: No mapping between account names and security IDs.",
        "options": [{"key": k, "label": labels[k][0], "effect": labels[k][1]} for k in keys],
        "recommendation": recommendation,
    }


def _payload_fault(**extra: Any) -> dict[str, Any]:
    return {
        "case_id": CASE,
        "injector_name": "OpenAEV Implant",
        "fault_kind": "payload",
        "payload_change": {
            "payload_id": "payload-1",
            "payload_name": "Scheduled task persistence",
            "change": CHANGE,
            "rollback": "Run the task as the current user again.",
        },
        **extra,
    }


def test_a_payload_fault_recommends_repair_payload_with_the_drafted_change_and_no_route() -> None:
    ask, payload, warnings = link.fault_card_at_create(
        KEY, _card("route", "route", "fixed", "accept", "accept_injector"), _payload_fault()
    )
    keys = [o["key"] for o in ask["options"]]
    assert keys[0] == "repair_payload" and "route" not in keys
    assert ask["recommendation"] == "repair_payload"
    assert f"\n{card_leads.DRAFTED_CHANGE_LEAD}" in ask["context"] and CHANGE in ask["context"]
    assert payload["fault_kind"] == "payload" and payload["payload_change"]["change"] == CHANGE
    assert any("#5724" in w and "route" in w for w in warnings)
    added = ask["options"][0]
    assert "Scheduled task persistence" in added["label"] and "re-runs on the corrected payload" in added["effect"]


def test_a_payload_fault_keeps_the_desk_own_repair_option_and_its_wording() -> None:
    card = _card("repair_payload", "repair_payload", "fixed", "accept")
    card["context"] = f"Proposed fix: {CHANGE}"
    ask, _payload, warnings = link.fault_card_at_create(KEY, card, _payload_fault())
    assert [o["key"] for o in ask["options"]] == ["repair_payload", "fixed", "accept"]
    assert ask["options"][0]["label"] == "Apply the fix" and ask["recommendation"] == "repair_payload"
    # The change is already in the context word for word: it is not repeated.
    assert ask["context"] == card["context"] and warnings == []


def test_a_drafted_change_without_a_kind_is_a_payload_fault_and_no_change_is_an_executor_fault() -> None:
    assert link.fault_kind({"payload_change": {"change": CHANGE}}) == "payload"
    assert link.fault_kind({"payload_change": "Use a free port"}) == "payload"
    assert link.fault_kind({}) == "executor" and link.fault_kind(None) == "executor"
    assert link.fault_kind({"fault_kind": "EXECUTOR", "payload_change": {"change": CHANGE}}) == "executor"


def test_an_executor_fault_route_names_the_injector_in_words() -> None:
    ask, payload, warnings = link.fault_card_at_create(
        KEY, _card("route", "route", "fixed", "accept"), {"case_id": CASE, "injector_name": "OpenAEV Implant"}
    )
    route = next(o for o in ask["options"] if o["key"] == "route")
    assert route["effect"] == f"The owner repairs it. {link.ROUTE_TARGET_LEAD}OpenAEV Implant."
    assert ask["recommendation"] == "route" and payload["fault_kind"] == "executor" and warnings == []


def test_a_route_that_already_names_its_target_is_kept_as_written() -> None:
    card = _card("route", "route", "fixed")
    card["options"][0]["label"] = "Send to the owner of OpenAEV Implant"
    ask, _payload, _warnings = link.fault_card_at_create(KEY, card, {"injector_name": "OpenAEV Implant"})
    assert ask["options"] == card["options"]


def test_a_route_with_no_readable_target_is_never_offered() -> None:
    hex_key = f"{desk.EXECUTION_FAILURE_PREFIX}49229430b5b54c1a9f3e2d1c0b9a8f7e:{CASE}"
    ask, _payload, warnings = link.fault_card_at_create(hex_key, _card("route", "route", "fixed", "accept"), {})
    assert [o["key"] for o in ask["options"]] == ["fixed", "accept"]
    assert ask["recommendation"] == "accept"
    assert f"\n{card_leads.ROUTE_UNAVAILABLE_LINE}" in ask["context"]
    assert warnings and "injector_name" in warnings[0]


def test_no_card_has_a_route_option_whose_effect_names_no_target() -> None:
    for payload in ({"injector_name": "OpenAEV Implant"}, {}, _payload_fault()):
        ask, _p, _w = link.fault_card_at_create(KEY, _card("route", "route", "fixed", "accept"), payload)
        for option in ask["options"]:
            if option["key"] == "route":
                assert "OpenAEV Implant" in f"{option['label']} {option['effect']}" or INJECTOR in option["effect"]


@pytest.mark.parametrize("key", ["ctem:validation:" + CASE, "openaev:detection-desk:gap:a:T1053.005:no_rule"])
def test_any_other_item_is_returned_as_given(key: str) -> None:
    card = _card("route", "route", "fixed")
    payload = {"payload_change": {"change": CHANGE}}
    assert link.fault_card_at_create(key, card, payload) == (card, payload, [])
    assert link.fault_card_at_create(KEY, None, payload) == (None, payload, [])


def test_recommendation_at_create_keeps_repair_payload_and_rewrites_fixed_to_it() -> None:
    kept, warning = link.recommendation_at_create(KEY, _card("repair_payload", "repair_payload", "fixed", "accept"))
    assert isinstance(kept, dict)
    assert kept["recommendation"] == "repair_payload" and warning is None
    rewritten, warning = link.recommendation_at_create(KEY, _card("fixed", "repair_payload", "fixed", "accept"))
    assert isinstance(rewritten, dict)
    assert rewritten["recommendation"] == "repair_payload" and warning and "#4591" in warning
    # repair_payload never keeps the card waiting: answering it hands the fault to the desk.
    assert all("keeps_waiting" not in o for o in rewritten["options"] if o["key"] == "repair_payload")


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, _query: Any) -> _Result:
        return _Result([r for r in self.rows if str(r.correlation_key).startswith("ctem:validation:")])

    async def get(self, _model: Any, item_id: Any) -> Any:
        return next((r for r in self.rows if str(r.id) == str(item_id)), None)


async def test_answering_repair_payload_keeps_the_gate_parked_until_the_desk_completes_the_fault() -> None:
    failure = SimpleNamespace(id=uuid.uuid4(), correlation_key=KEY, payload=_payload_fault(), title="Fault")
    gate = SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"ctem:validation:{CASE}",
        status="blocked",
        blocked_on=[str(failure.id)],
        blocked_reason=link.parked_reason([str(failure.id)]),
        payload={},
        needs_human=None,
        description="",
        last_activity_at=None,
    )
    assert desk.EXECUTION_FAILURE_REPAIR_PAYLOAD not in link.RELEASING_ANSWERS
    db: Any = _Db([failure, gate])
    assert await link.release_on_answer(db, failure, option="repair_payload", now=NOW) == 0
    assert link.is_parked(gate.blocked_reason)


def test_the_desk_prompts_classify_the_fault_and_repair_a_payload_fault() -> None:
    by_name = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    finished = by_name["Simulation finished"]
    assert desk.EXECUTION_FAULT_KIND_RULE in finished
    for word in ("fault_kind", "payload_change", "openaev-payload-creator", "ctem.production_change", "rollback"):
        assert word in finished
    assert "for a payload fault recommend repair_payload" in finished
    answered = next(p for name, p in by_name.items() if "repair_payload" in p and name != "Simulation finished")
    assert "complete the item done" in answered and "corrected payload" in answered
