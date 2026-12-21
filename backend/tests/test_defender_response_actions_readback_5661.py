"""#5661: a detection rule's response actions are read back after a write and shown on read.

Graph may answer a PATCH or POST with success and store fewer or other response actions. The rule
tools read the rule back and answer an error naming what was sent and what is stored; the read
tools list each action's type and identifier; a malformed action item is refused before any call.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_defender_detection_rules import _STORED_RULE, _call, _executor, _Graph

_DEVICE_QUERY = "DeviceProcessEvents | project Timestamp, DeviceId, ReportId, InitiatingProcessSHA1"
_ISOLATE = {
    "@odata.type": "#microsoft.graph.security.isolateDeviceResponseAction",
    "identifier": "deviceId",
    "isolationType": "full",
}
_RESTRICT = {"@odata.type": "#microsoft.graph.security.restrictAppExecutionResponseAction", "identifier": "deviceId"}


# How Graph stores those two actions since 2026-10-01 (#6378): detectionAction.automatedActions.
_STORED = {
    id(_ISOLATE): ("isolateDevices", {"deviceIdColumn": "DeviceId", "isolationType": "full"}),
    id(_RESTRICT): ("restrictAppExecutions", {"deviceIdColumn": "DeviceId"}),
}


def _rule(actions: list[dict[str, Any]]) -> dict[str, Any]:
    automated: dict[str, list[dict[str, Any]]] = {}
    for action in actions:
        kind, item = _STORED[id(action)]
        automated.setdefault(kind, []).append(item)
    detection_action = {k: v for k, v in _STORED_RULE["detectionAction"].items() if k != "responseActions"}
    return {
        **_STORED_RULE,
        "queryCondition": {"queryText": _DEVICE_QUERY},
        "detectionAction": {**detection_action, "automatedActions": automated},
    }


@pytest.mark.asyncio
async def test_a_patch_graph_accepts_but_does_not_store_answers_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # The stored rule, the 204 PATCH, then the read-back still holding the old single action.
    graph = _Graph((200, _rule([_ISOLATE])), (204, {}), (200, _rule([_ISOLATE])))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "update_defender_detection_rule", rule_id="72", response_actions=[_ISOLATE, _RESTRICT]
    )

    assert answer.startswith("Error: Defender did not store the response actions as sent")
    assert "Missing from the stored rule: restrictAppExecutions (deviceIdColumn=DeviceId)" in answer
    assert "updated" not in answer
    assert [c["method"] for c in graph.calls] == ["get", "patch", "get"]


@pytest.mark.asyncio
async def test_both_actions_stored_answers_updated_and_the_read_lists_each_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = _rule([_ISOLATE, _RESTRICT])
    graph = _Graph((200, _rule([_ISOLATE])), (204, {}), (200, stored), (200, stored), (200, {"value": [stored]}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "update_defender_detection_rule", rule_id="72", response_actions=[_ISOLATE, _RESTRICT]
    )
    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules")

    assert "updated" in answer and "automatedActions" in answer
    assert "isolateDevices (deviceIdColumn=DeviceId, isolationType=full)" in got
    assert "restrictAppExecutions (deviceIdColumn=DeviceId)" in got
    assert "Response actions: 2 automated (isolateDevices, restrictAppExecutions)" in listed


@pytest.mark.asyncio
async def test_an_action_without_its_odata_type_is_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "update_defender_detection_rule", rule_id="72", response_actions=[{"identifier": "deviceId"}]
    )

    assert answer.startswith("Error: Defender cannot apply") and "no @odata.type" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_an_unknown_type_or_a_wrong_identifier_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    unknown = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_DEVICE_QUERY,
        alert_title="x",
        response_actions=[{"@odata.type": "#microsoft.graph.security.wipeDeviceResponseAction", "identifier": "x"}],
    )
    wrong = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        response_actions=[{**_RESTRICT, "identifier": "sha1"}],
    )

    assert "unknown type" in unknown and "wipeDeviceResponseAction" in unknown
    assert "restrictAppExecutionResponseAction needs an identifier among deviceid, not sha1" in wrong
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_create_whose_actions_are_not_stored_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((201, {"id": "81"}), (200, _rule([])))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_DEVICE_QUERY,
        alert_title="x",
        response_actions=[_ISOLATE],
    )

    assert answer.startswith("Error: Defender did not store the response actions as sent")
    assert "id: 81" in answer
    assert [c["method"] for c in graph.calls] == ["post", "get"]


@pytest.mark.asyncio
async def test_a_create_whose_actions_are_stored_answers_created(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((201, {"id": "82"}), (200, _rule([_ISOLATE])))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_DEVICE_QUERY,
        alert_title="x",
        response_actions=[_ISOLATE],
    )

    assert answer.startswith("Custom detection rule created (id: 82)")
