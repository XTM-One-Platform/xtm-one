"""The PIR draft validation gate key is derived from the draft, never the agent's choice (#6167).

``apply_opencti_draft`` on a fleet carrying ``PIR_DRAFT_GATE_KEYS`` reads the draft whole:
any object or relationship marked above TLP:GREEN, or any detection, indicator pattern or
hunt rule (staged as ``indicator``), means ``pir.draft_validation.high``; else
``pir.draft_validation``. A derived key that waits at the fleet's level (pins included)
applies nothing until a person answered the draft's approval card; the answer names the
derived key either way. Pinned here with the four acceptance cases of the issue.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.agents.builtin_fleet_docs import (
    BUILTIN_FLEET_STRUCTURED,
    PIR_DRAFT_VALIDATION_GATE,
    PIR_DRAFT_VALIDATION_HIGH_GATE,
)
from app.agents.builtin_fleets import CTEM_LOOP_SLUG
from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti.draft_fingerprint import derived_gate
from app.services.fleet_autonomy import effective_gates, fleet_gate_keys, waiting_gate_keys
from app.tools.base import CallableToolExecutor, ToolCall

LOW, HIGH = PIR_DRAFT_VALIDATION_GATE, PIR_DRAFT_VALIDATION_HIGH_GATE


def _marking(name: str) -> dict[str, str]:
    return {"definition": name, "definition_type": "TLP"}


RED_REPORT = {"id": "r-1", "entity_type": "Report", "objectMarking": [_marking("TLP:RED")]}
CLEAR_REPORT = {"id": "r-2", "entity_type": "Report", "objectMarking": [_marking("TLP:CLEAR")]}
GREEN_MALWARE = {"id": "m-1", "entity_type": "Malware", "objectMarking": [_marking("TLP:GREEN")]}
RULE = {"id": "i-1", "entity_type": "Indicator", "objectMarking": [_marking("TLP:GREEN")]}


def _waiting(level: str, pins: dict[str, str] | None = None) -> frozenset[str]:
    gates = effective_gates(BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"], None, pins=pins)
    return waiting_gate_keys(level, gates)


# ---------------------------------------------------------------------------
# The derivation (pure)
# ---------------------------------------------------------------------------


def test_a_marking_above_green_derives_the_high_key() -> None:
    key, why = derived_gate([CLEAR_REPORT, RED_REPORT], [], LOW, HIGH)
    assert key == HIGH and "TLP:RED" in why


@pytest.mark.parametrize("name", ["TLP:AMBER", "TLP:AMBER+STRICT", "TLP:RED"])
def test_every_tlp_above_green_is_high(name: str) -> None:
    node = {"id": "x", "entity_type": "Note", "objectMarking": [_marking(name)]}
    assert derived_gate([node], [], LOW, HIGH)[0] == HIGH


def test_a_rule_derives_the_high_key_whatever_its_marking() -> None:
    assert derived_gate([CLEAR_REPORT, RULE], [], LOW, HIGH)[0] == HIGH


def test_a_relationship_marked_above_green_derives_the_high_key() -> None:
    rel = {"id": "rel-1", "objectMarking": [_marking("TLP:AMBER")]}
    assert derived_gate([CLEAR_REPORT], [rel], LOW, HIGH)[0] == HIGH


def test_clear_and_green_only_derive_the_low_key() -> None:
    key, _ = derived_gate([CLEAR_REPORT, GREEN_MALWARE, {"id": "u", "entity_type": "Report"}], [{"id": "e"}], LOW, HIGH)
    assert key == LOW


def test_the_fleet_carries_both_rows() -> None:
    keys = fleet_gate_keys(BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"])
    assert {LOW, HIGH} <= keys


# ---------------------------------------------------------------------------
# apply_opencti_draft enforces it (the four acceptance tests of #6167)
# ---------------------------------------------------------------------------


async def _apply(
    entities: list[dict[str, Any]],
    waiting: frozenset[str],
    card: str | None = None,
) -> tuple[str, list[str]]:
    executor = CallableToolExecutor()
    validated: list[str] = []

    async def _card(_draft_id: str) -> str | None:
        return card

    build_tools(
        "https://octi.test||static-token",
        executor,
        autonomous=True,
        gated_draft_validation=True,
        draft_card_fn=_card,
        draft_gate_keys=(LOW, HIGH),
        waiting_gates=waiting,
    )

    async def _fake(self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        query, variables = body.get("query", ""), body.get("variables") or {}
        if "draftWorkspaceValidate" in query:
            validated.append(str(variables.get("id")))
            payload: dict[str, Any] = {"data": {"draftWorkspaceValidate": {"id": "work-1"}}}
        elif "draftWorkspaceEntities" in query:
            edges = [{"node": n} for n in entities]
            payload = {"data": {"draftWorkspaceEntities": {"pageInfo": {"hasNextPage": False}, "edges": edges}}}
        elif "draftWorkspaceRelationships" in query:
            payload = {"data": {"draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []}}}
        elif "draftWorkspace" in query:
            status = "validated" if validated else "open"
            payload = {"data": {"draftWorkspace": {"id": "d-1", "name": "Filing", "draft_status": status}}}
        else:
            payload = {"data": {}}
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    with patch.object(httpx.AsyncClient, "request", _fake):
        result = await executor.execute_tool(
            ToolCall(id="a", name="apply_opencti_draft", arguments={"draft_id": "d-1"})
        )
    return str(result.content), validated


@pytest.mark.asyncio
async def test_at_medium_a_tlp_red_filing_does_not_apply_and_names_the_high_key_waiting() -> None:
    result, validated = await _apply([RED_REPORT], _waiting("medium"))
    assert validated == [], "TLP:RED content may not reach the live data without a person"
    assert result.startswith("Error:") and "Nothing was changed" in result
    assert f"gate {HIGH} waits for a person" in result and "TLP:RED" in result


@pytest.mark.asyncio
async def test_at_medium_a_clear_and_green_filing_applies_and_names_the_low_key() -> None:
    result, validated = await _apply([CLEAR_REPORT, GREEN_MALWARE], _waiting("medium"))
    assert validated == ["d-1"], result
    assert f"Gate {LOW} (derived from the draft" in result and "runs without approval" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(("entities", "key"), [([RED_REPORT], HIGH), ([CLEAR_REPORT, GREEN_MALWARE], LOW)])
async def test_at_low_both_apply_and_the_derived_key_is_recorded(entities: list[dict[str, Any]], key: str) -> None:
    result, validated = await _apply(entities, _waiting("low"))
    assert validated == ["d-1"], result
    assert f"Gate {key} (derived from the draft" in result


@pytest.mark.asyncio
async def test_the_high_row_pinned_to_wait_at_low_pauses_the_tlp_red_filing() -> None:
    waiting = _waiting("low", {HIGH: "wait"})
    assert HIGH in waiting and LOW not in waiting
    result, validated = await _apply([RED_REPORT], waiting)
    assert validated == [] and f"gate {HIGH} waits for a person" in result


@pytest.mark.asyncio
async def test_a_waiting_key_applies_once_a_person_answered_the_card() -> None:
    from app.integrations.providers.opencti.draft_fingerprint import summarize

    shown = "\n".join(summarize([RED_REPORT]).lines())
    result, validated = await _apply([RED_REPORT], _waiting("medium"), card=shown)
    assert validated == ["d-1"], result
    assert f"Gate {HIGH} (derived from the draft" in result and "approved by the person" in result
