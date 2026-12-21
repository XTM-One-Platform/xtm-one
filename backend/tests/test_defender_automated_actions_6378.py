"""#6378: a detection rule's automated response goes through detectionAction.automatedActions.

Graph removed ``detectionAction.responseActions`` from the resource on 2026-10-01 and ignores it on
write, so neither an addition nor a removal was stored. The rule tools now write the automatedActionSet
(one list per action kind, each item naming its query columns), never responseActions; they read both
forms and say which one each stored action is in; a legacy action Graph no longer changes is never
answered "updated".
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_defender_detection_rules import _STORED_RULE, _call, _executor, _Graph

_DEVICE_QUERY = "DeviceProcessEvents | project Timestamp, DeviceId, ReportId"
_COLLECT = {"action": "collectInvestigationPackages", "deviceIdColumn": "DeviceId"}
_LEGACY_COLLECT = {
    "@odata.type": "#microsoft.graph.security.collectInvestigationPackageResponseAction",
    "identifier": "deviceId",
}


def _rule(
    automated: dict[str, list[dict[str, Any]]] | None = None, legacy: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    detection_action: dict[str, Any] = {
        k: v for k, v in _STORED_RULE["detectionAction"].items() if k != "responseActions"
    }
    if automated is not None:
        detection_action["automatedActions"] = automated
    if legacy is not None:
        detection_action["responseActions"] = legacy
    return {**_STORED_RULE, "queryCondition": {"queryText": _DEVICE_QUERY}, "detectionAction": detection_action}


def _non_empty(action_set: dict[str, list[Any]]) -> dict[str, list[Any]]:
    return {k: v for k, v in action_set.items() if v}


@pytest.mark.asyncio
async def test_adding_one_action_on_an_empty_rule_patches_automated_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _rule({"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]})
    graph = _Graph((200, _rule({})), (204, {}), (200, stored), (200, stored))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[_COLLECT])
    got = await _call(executor, "get_defender_detection_rule", rule_id="72")

    sent = graph.calls[1]["json"]["detectionAction"]
    assert graph.calls[1]["method"] == "patch"
    assert "responseActions" not in sent
    assert _non_empty(sent["automatedActions"]) == {"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]}
    assert "updated" in answer and "automatedActions" in answer
    assert "Automated actions: collectInvestigationPackages (deviceIdColumn=DeviceId)" in got


@pytest.mark.asyncio
async def test_clearing_a_rule_holding_one_automated_action_answers_updated_when_stored_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holding = _rule({"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]})
    graph = _Graph((200, holding), (204, {}), (200, _rule({})))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[])

    sent = graph.calls[1]["json"]["detectionAction"]
    assert "responseActions" not in sent
    # Every kind is sent with an empty list, so a stored list of any kind is cleared.
    assert sent["automatedActions"] and _non_empty(sent["automatedActions"]) == {}
    assert sent["automatedActions"]["collectInvestigationPackages"] == []
    assert answer.startswith("Custom detection rule 72 updated") and "Stored automated actions: none" in answer


@pytest.mark.asyncio
async def test_clearing_that_defender_does_not_store_answers_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    holding = _rule({"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]})
    graph = _Graph((200, holding), (204, {}), (200, holding))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[])

    assert answer.startswith("Error: Defender did not store the response actions as sent")
    assert "Sent: none." in answer and "Stored: collectInvestigationPackages (deviceIdColumn=DeviceId)" in answer
    assert "updated" not in answer


@pytest.mark.asyncio
async def test_a_legacy_only_rule_is_shown_as_legacy_and_clearing_it_is_never_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_rule = _rule(legacy=[_LEGACY_COLLECT])
    graph = _Graph(
        (200, legacy_rule), (200, {"value": [legacy_rule]}), (200, legacy_rule), (204, {}), (200, legacy_rule)
    )
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")
    listed = await _call(executor, "list_defender_detection_rules")
    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[])

    assert "Automated actions: none" in got
    assert "Legacy response actions" in got and "collectInvestigationPackageResponseAction (identifier=deviceId)" in got
    assert "Response actions: 1 legacy (collectInvestigationPackageResponseAction)" in listed
    # The stored legacy entry is never sent back.
    assert "responseActions" not in graph.calls[3]["json"]["detectionAction"]
    assert answer.startswith("Error:") and "updated" not in answer
    assert "legacy response actions" in answer and "Defender portal" in answer


@pytest.mark.asyncio
async def test_clearing_a_legacy_rule_that_graph_does_clear_answers_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, _rule(legacy=[_LEGACY_COLLECT])), (204, {}), (200, _rule({})))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[])

    assert answer.startswith("Custom detection rule 72 updated")


@pytest.mark.asyncio
async def test_create_sends_automated_actions_and_no_response_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _rule({"isolateDevices": [{"deviceIdColumn": "DeviceId", "isolationType": "full"}]})
    graph = _Graph((201, {"id": "90"}), (200, stored))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_DEVICE_QUERY,
        alert_title="x",
        response_actions=[{"action": "isolateDevices", "deviceIdColumn": "DeviceId", "isolationType": "full"}],
    )

    body = graph.calls[0]["json"]["detectionAction"]
    assert "responseActions" not in body
    assert _non_empty(body["automatedActions"]) == {
        "isolateDevices": [{"deviceIdColumn": "DeviceId", "isolationType": "full"}]
    }
    assert answer.startswith("Custom detection rule created (id: 90)")


@pytest.mark.asyncio
async def test_a_legacy_item_maps_onto_its_automated_action(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _rule({"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]})
    graph = _Graph((200, _rule({})), (204, {}), (200, stored))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", response_actions=[_LEGACY_COLLECT])

    sent = graph.calls[1]["json"]["detectionAction"]["automatedActions"]
    assert _non_empty(sent) == {"collectInvestigationPackages": [{"deviceIdColumn": "DeviceId"}]}
    assert "updated" in answer


@pytest.mark.asyncio
async def test_an_unknown_action_or_a_column_it_does_not_take_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    unknown = await _call(
        executor, "update_defender_detection_rule", rule_id="72", response_actions=[{"action": "wipeDevices"}]
    )
    wrong = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        response_actions=[{"action": "isolateDevices", "sha1Column": "SHA1"}],
    )
    no_column = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        response_actions=[{"action": "restrictAppExecutions"}],
    )

    assert "unknown action wipeDevices" in unknown
    assert "isolateDevices takes deviceIdColumn, isolationType, not sha1Column" in wrong
    assert "restrictAppExecutions needs a query column in deviceIdColumn" in no_column
    assert graph.calls == []


@pytest.mark.asyncio
async def test_an_automated_action_column_the_query_does_not_project_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph((200, _rule({})))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        response_actions=[{"action": "stopAndQuarantineFiles", "deviceIdColumn": "DeviceId", "sha1Column": "SHA1"}],
    )

    assert "stopAndQuarantineFiles needs the column SHA1" in answer and "does not project" in answer
    assert [c["method"] for c in graph.calls] == ["get"]
