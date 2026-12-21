"""#5649: a Defender rule change is checked applicable before any write, and before its gate.

Defender refuses (or cannot act on) a custom detection rule that breaks one of its limits. The rule
tools check them first, refuse with the reason and nothing written, and ``validate`` checks only. The
detection desk checks a change before it is proposed, so a refused change never becomes a decision,
at any autonomy level.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.integrations.providers import defender as df
from tests.test_defender_detection_rules import _QUERY, _STORED_RULE, _call, _executor, _Graph

_HASH_QUERY = (
    'DeviceProcessEvents | where InitiatingProcessFileName =~ "powershell.exe" '
    "| project Timestamp, DeviceId, ReportId, InitiatingProcessSHA1"
)
_QUARANTINE = {
    "@odata.type": "#microsoft.graph.security.stopAndQuarantineFileResponseAction",
    "identifier": "initiatingProcessSHA1",
    "deviceGroupIds": [],
}


@pytest.mark.asyncio
async def test_more_than_three_dynamic_properties_are_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="{{DeviceName}} ran {{FileName}}",
        description="By {{AccountName}} from {{InitiatingProcessFileName}} at {{Timestamp}}",
    )

    assert answer.startswith("Error: Defender cannot apply")
    assert "5 distinct dynamic properties" in answer and "at most 3" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_an_entity_on_a_column_the_query_does_not_project_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        impacted_assets=[{"type": "user", "identifier": "AccountObjectId"}],
    )

    assert "AccountObjectId" in answer and "does not project" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_response_action_without_its_identifier_column_is_refused_on_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph((200, _STORED_RULE))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[_QUARANTINE])

    assert "InitiatingProcessSHA1" in answer and "does not project" in answer
    # The stored rule is read, nothing is patched.
    assert [c["method"] for c in graph.calls] == ["get"]


@pytest.mark.asyncio
async def test_a_file_action_on_a_signed_system_interpreter_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {**_STORED_RULE, "queryCondition": {"queryText": _HASH_QUERY}}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[_QUARANTINE])

    assert "powershell.exe" in answer and "signed operating-system binary" in answer
    assert [c["method"] for c in graph.calls] == ["get"]


@pytest.mark.asyncio
async def test_a_process_kill_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        response_actions=[{"@odata.type": "#microsoft.graph.security.killProcessResponseAction"}],
    )

    assert "no process kill action" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_validate_checks_an_applicable_rule_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {"value": []}), (200, {"results": []}), (200, _STORED_RULE))
    executor = _executor(monkeypatch, graph)

    created = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="{{DeviceName}} spawned a shell",
        impacted_assets=[{"type": "device", "identifier": "DeviceId"}],
        validate=True,
    )
    updated = await _call(
        executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed", validate=True
    )

    assert created.startswith("Applicable") and updated.startswith("Applicable")
    # Reads only: the rules list, the stored rule and the query compile in advanced hunting (#6047).
    assert all(c["method"] == "get" or c["url"].endswith("/runHuntingQuery") for c in graph.calls)


@pytest.mark.asyncio
async def test_an_applicable_rule_is_still_created_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((201, {"id": "80"}))
    executor = _executor(monkeypatch, graph)
    query = "DeviceFileEvents | project Timestamp, DeviceId, ReportId, SHA1, FileName"
    action = {"@odata.type": "#microsoft.graph.security.stopAndQuarantineFileResponseAction", "identifier": "sha1"}

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=query,
        alert_title="x",
        response_actions=[action],
    )

    assert "id: 80" in answer
    # The legacy item shape maps onto the automated action set (#6378); responseActions is never sent.
    sent = graph.calls[0]["json"]["detectionAction"]
    assert "responseActions" not in sent
    assert sent["automatedActions"]["stopAndQuarantineFiles"] == [{"sha1Column": "SHA1"}]


def test_both_tool_schemas_state_the_limits_and_take_validate() -> None:
    from app.tools.base import CallableToolExecutor

    tools = {t.name: t for t in df.build_tools(token="tenant||client||secret", executor=CallableToolExecutor())}
    for name in ("create_defender_detection_rule", "update_defender_detection_rule"):
        tool = tools[name]
        assert "validate" in tool.input_schema["properties"]
        assert "more than 3 distinct" in tool.description and "process kill" in tool.description


def _simulation_finished_prompt() -> str:
    return str(next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"])


def test_the_desk_checks_a_change_before_its_gate_and_files_no_card_for_a_refused_one() -> None:
    rule = desk.APPLICABILITY_RULE
    assert "validate true" in rule
    assert "never offered to a person and never filed as a decision" in rule
    assert "never a second card on the same change" in rule
    prompt = _simulation_finished_prompt()
    assert rule in prompt and prompt.index(rule) < prompt.index("Any other such gap is needs_human")


def test_a_refused_change_files_no_decision_at_any_autonomy_level_autonomous_included() -> None:
    # The check precedes the gate, so the gate's autonomy behaviour is untouched: at autonomous the
    # gate files nothing, and a refused change adds no decision either; a refused applied change is
    # noted, never re-filed as a card.
    rule = desk.APPLICABILITY_RULE
    assert "needs_human" not in rule and "ask card" not in rule
    answered: dict[str, Any] = next(
        a for a in desk.DETECTION_DESK_ASSIGNMENTS if "rule change" in str(a.get("prompt", ""))
    )
    assert "never a new card for the same change" in answered["prompt"]
    assert "never a process kill" in desk.NO_RESPONSE_CHANGE_RULE
