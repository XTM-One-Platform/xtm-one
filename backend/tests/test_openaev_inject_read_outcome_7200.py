# SPDX-License-Identifier: Apache-2.0
"""OpenAEV inject reads give the outcome first and tie each row to its inject (xtm-one #7200).

``manage_openaev_inject`` ``get`` sent the injector contract's definition twice
ahead of the status and the scores, ``list`` left out the planned delay, and
``results`` left out the inject id and the sent time while repeating the same
explanations under every inject.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, injects
from app.integrations.providers.openaev._common import JSON_READ_CHARS, inject_read_answer
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
CONTRACT = "3f1f4a7e-5b0c-4a55-9d0e-0a4f6f1c7200"
RAN = "An execution status only says whether the attack RAN"


def _implant_inject() -> dict[str, Any]:
    """An implant inject as OpenAEV 3.261221.0 answers it, its long parts at the size seen live or above."""
    fields = {"fields": [{"key": f"field-{i}", "label": "x" * 60} for i in range(70)]}
    return {
        "inject_id": "i1",
        "inject_title": "Dump credentials",
        "inject_enabled": True,
        "inject_depends_duration": 600,
        "inject_exercise": "sim-1",
        "inject_injector_contract": {
            "convertedContent": fields,
            "injector_contract_id": CONTRACT,
            "injector_contract_content": json.dumps(fields),
            "injector_contract_payload": {
                "payload_id": "p1",
                "command_content": "run-the-dump " + "a" * 4000,
                "payload_cleanup_command": "remove-the-dump",
            },
        },
        "inject_assets": ["a1"],
        "inject_asset_groups": [],
        "inject_content": {"expectations": [{"expectation_type": "DETECTION"}]},
        "inject_expectations": [
            {"inject_expectation_id": f"e{i}", "inject_expectation_type": kind, "inject_expectation_score": 100.0}
            for i, kind in enumerate(("PREVENTION", "DETECTION"))
        ],
        "inject_status": {
            "status_id": "st1",
            "status_name": "SUCCESS",
            "status_payload_output": {"command_content": "run-the-dump " + "a" * 4000},
            "status_traces": [{"execution_message": "b" * 9000, "execution_action": "COMPLETE"}],
            "tracking_sent_date": "2026-12-28T10:00:00Z",
        },
    }


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


async def _run(monkeypatch: pytest.MonkeyPatch, body: Any, **arguments: Any) -> str:
    async def fake_api(*_a: Any, **_kw: Any) -> tuple[_Resp, None]:
        return _Resp(body), None

    monkeypatch.setattr(injects, "_api", fake_api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_inject", arguments={"parent_id": "sim-1", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


@pytest.mark.parametrize("scope", ["simulation", "global"])
async def test_get_gives_the_outcome_in_the_first_read(monkeypatch: pytest.MonkeyPatch, scope: str) -> None:
    content = await _run(monkeypatch, _implant_inject(), action="get", scope=scope, inject_id="i1")
    targets, contract_line, body = content.split("\n", 2)
    assert targets.startswith("Targets stored: 0 asset group(s), 1 asset(s) [a1]")
    assert contract_line == (
        f"Contract definition left out: get_openaev_injector_contract(contract_id='{CONTRACT}') reads its fields."
    )
    assert "[truncated" in body
    for fact in ('"status_name": "SUCCESS"', '"tracking_sent_date"', '"inject_expectation_score": 100.0'):
        assert fact in body
    assert '"inject_depends_duration": 600' in body and '"inject_exercise": "sim-1"' in body


def test_get_drops_both_definition_copies_and_nothing_else() -> None:
    inject = _implant_inject()
    before = copy.deepcopy(inject)
    body = json.loads(inject_read_answer(inject, limit=10 * JSON_READ_CHARS).split("\n", 2)[2])
    assert inject == before
    contract = body["inject_injector_contract"]
    assert contract == {
        k: v
        for k, v in before["inject_injector_contract"].items()
        if k not in ("convertedContent", "injector_contract_content")
    }
    assert contract["injector_contract_payload"]["payload_cleanup_command"] == "remove-the-dump"
    # The long parts of the status follow the scores, before the payload text.
    assert {**body["inject_status"], **{k: body[k] for k in ("status_traces", "status_payload_output")}} == before[
        "inject_status"
    ]
    assert list(body)[-6:] == [
        "inject_status",
        "inject_expectations",
        "status_traces",
        "status_payload_output",
        "inject_injector_contract",
        "inject_content",
    ]


@pytest.mark.parametrize("contract", ["c1", None, {"injector_contract_id": "c1"}])
def test_get_says_nothing_of_a_definition_openaev_did_not_send(contract: Any) -> None:
    answer = inject_read_answer({"inject_id": "i1", "inject_injector_contract": contract, "inject_status": None})
    assert json.loads(answer.splitlines()[-1])["inject_injector_contract"] == contract
    assert "Contract definition" not in answer


async def test_list_shows_the_planned_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"inject_id": f"i{delay}", "inject_title": "Step", "inject_enabled": True, "inject_depends_duration": delay}
        for delay in (0, 600)
    ]
    content = await _run(monkeypatch, {"content": rows, "totalElements": 2}, action="list", scope="simulation")
    assert content.splitlines()[1:] == [
        "- Step (id: i0) enabled=True planned=start+0s",
        "- Step (id: i600) enabled=True planned=start+600s",
    ]


async def test_results_tie_each_row_to_its_inject_and_explain_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing_unmeasurable(*_a: Any, **_kw: Any) -> str:
        return ""

    monkeypatch.setattr(
        "app.integrations.providers.openaev.expectation_coverage.unmeasurable_results_line", nothing_unmeasurable
    )
    scores = [
        {"type": kind, "avgResult": "SUCCESS", "distribution": [{"id": "SUCCESS", "value": 1}]}
        for kind in ("PREVENTION", "DETECTION")
    ]
    ran = {"status_name": "SUCCESS", "tracking_sent_date": "2026-12-28T10:00:00.123Z"}
    rows = [
        {"inject_id": "i1", "inject_title": "Step", "inject_status": ran, "inject_expectation_results": scores},
        {"inject_id": "i2", "inject_title": "Step", "inject_status": ran, "inject_expectation_results": scores},
        {"inject_id": "i3", "inject_title": "Step", "inject_status": {"status_name": "DRAFT"}},
    ]
    content = await _run(monkeypatch, rows, action="results", scope="simulation")
    lines = content.splitlines()
    assert [line for line in lines if line.startswith("===")] == [f"=== Step (id: i{n}) ===" for n in (1, 2, 3)]
    assert [line for line in lines if line.startswith("  Execution status")] == [
        "  Execution status: SUCCESS, sent 2026-12-28T10:00:00Z",
        "  Execution status: SUCCESS, sent 2026-12-28T10:00:00Z",
        "  Execution status: DRAFT",
    ]
    for explanation in (RAN, "whether the defense worked", "SUCCESS means the attack was BLOCKED", "was SEEN"):
        assert content.count(explanation) == 1, explanation
    assert content.count("[PREVENTION] SUCCESS") == 2
