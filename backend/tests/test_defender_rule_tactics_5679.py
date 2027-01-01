"""#5679: a custom detection rule update rebuilds ``alertTemplate.tactics`` from the request.

Defender validates ``tactics`` (``mitreTechniques`` and ``category`` are deprecated) and expands a
sub-technique to its parent: a rule created under CommandAndControl with T1059.001 stores T1059 under
CommandAndControl, which Defender then refuses on every write of the template. The update never
re-sends that stored list, and ``validate`` checks the body the PATCH will send.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from tests.test_defender_detection_rules import _QUERY, _STORED_RULE, _call, _executor, _Graph

_BAD_TACTICS = [
    {
        "tactic": "commandAndControl",
        "techniques": [
            {"technique": "T1105"},
            {"technique": "T1059", "subTechniques": ["T1059.001"]},
        ],
    }
]
_STORED_BAD: dict[str, Any] = {
    **_STORED_RULE,
    "detectionAction": {
        **_STORED_RULE["detectionAction"],
        "alertTemplate": {
            **_STORED_RULE["detectionAction"]["alertTemplate"],
            "category": "CommandAndControl",
            "mitreTechniques": ["T1105", "T1059", "T1059.001"],
            "tactics": _BAD_TACTICS,
        },
    },
}


def _sent_template(graph: _Graph) -> dict[str, Any]:
    patch = next(c for c in graph.calls if c["method"] == "patch")
    return patch["json"]["detectionAction"]["alertTemplate"]


@pytest.mark.asyncio
async def test_update_with_techniques_sends_only_the_requested_tactics(monkeypatch):
    graph = _Graph((200, _STORED_BAD), (200, {}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        mitre_techniques=["T1105"],
        category="CommandAndControl",
    )

    assert "updated" in answer
    template = _sent_template(graph)
    assert template["tactics"] == [{"tactic": "CommandAndControl", "techniques": [{"technique": "T1105"}]}]
    assert template["mitreTechniques"] == ["T1105"]


@pytest.mark.asyncio
async def test_a_title_only_update_drops_the_stored_techniques_defender_refuses(monkeypatch):
    graph = _Graph((200, _STORED_BAD), (200, {}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed")

    template = _sent_template(graph)
    assert template["title"] == "Renamed"
    assert template["tactics"] == [{"tactic": "CommandAndControl", "techniques": [{"technique": "T1105"}]}]
    assert "T1059" in answer and "dropped" in answer


@pytest.mark.asyncio
async def test_validate_checks_the_body_the_patch_will_send(monkeypatch):
    graph = _Graph((200, _STORED_BAD))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        mitre_techniques=["T1105", "T1059.001"],
        category="CommandAndControl",
        validate=True,
    )

    assert answer.startswith("Error: Defender cannot apply")
    assert "T1059.001" in answer and "Execution" in answer
    assert all(c["method"] != "patch" for c in graph.calls)


@pytest.mark.asyncio
async def test_validate_of_a_title_change_names_the_stored_techniques_it_drops(monkeypatch):
    graph = _Graph((200, _STORED_BAD))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed", validate=True)

    assert answer.startswith("Applicable") and "T1059" in answer
    assert all(c["method"] != "patch" for c in graph.calls)


@pytest.mark.asyncio
async def test_create_builds_tactics_from_the_category_and_the_techniques(monkeypatch):
    graph = _Graph((201, {"id": "73"}))
    executor = _executor(monkeypatch, graph)

    await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        category="CommandAndControl",
        mitre_techniques=["T1105"],
    )

    template = graph.calls[0]["json"]["detectionAction"]["alertTemplate"]
    assert template["tactics"] == [{"tactic": "CommandAndControl", "techniques": [{"technique": "T1105"}]}]
    assert template["mitreTechniques"] == ["T1105"]


@pytest.mark.asyncio
async def test_create_refuses_a_sub_technique_outside_the_category(monkeypatch):
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        category="CommandAndControl",
        mitre_techniques=["T1105", "T1059.001"],
    )

    assert answer.startswith("Error: Defender cannot apply") and "T1059.001" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_category_that_is_not_a_tactic_takes_no_technique(monkeypatch):
    # #5915: Defender refuses any technique under a deprecated category; nothing reaches Graph.
    graph = _Graph((201, {"id": "74"}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        category="SuspiciousActivity",
        mitre_techniques=["T1059.001"],
    )

    assert answer.startswith("Error: Defender cannot apply")
    assert "not allowed under the category SuspiciousActivity" in answer and "DefenseEvasion" in answer
    assert graph.calls == []


@pytest.mark.asyncio
async def test_without_the_catalogue_the_check_is_skipped(monkeypatch):
    graph = _Graph((200, _STORED_BAD), (200, {}))
    executor = _executor(monkeypatch, graph)

    async def _unavailable():
        return None

    monkeypatch.setattr(df, "_technique_tactics", _unavailable)

    await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        mitre_techniques=["T1105"],
        category="CommandAndControl",
    )

    assert _sent_template(graph)["tactics"] == [{"tactic": "CommandAndControl", "techniques": [{"technique": "T1105"}]}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"mitre_techniques": ["T1105"], "category": "CommandAndControl"}, {"alert_title": "Renamed"}],
    ids=["requested", "stored"],
)
@pytest.mark.parametrize(
    ("connected", "readable", "said"),
    [
        (False, False, "no MITRE ATT&CK integration is connected"),
        (True, False, "integration could not be read"),
        (True, True, None),
    ],
    ids=["not-connected", "unreadable", "checked"],
)
async def test_validate_of_an_update_says_when_the_techniques_were_not_checked(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], connected: bool, readable: bool, said: str | None
) -> None:
    """#7563: without a MITRE ATT&CK catalogue the check is skipped, and the answer says why."""
    graph = _Graph((200, _STORED_BAD))
    executor = _executor(monkeypatch, graph)

    async def _connected() -> bool:
        return connected

    async def _unreadable() -> None:
        return None

    monkeypatch.setattr("app.services.stix_extraction.knowledge.attack_connected", _connected)
    if not readable:
        monkeypatch.setattr(df, "_technique_tactics", _unreadable)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", validate=True, **change)

    assert answer.startswith("Applicable"), answer
    assert ("were not checked against the category" in answer) is (said is not None)
    assert said is None or said in answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "change"),
    [
        (
            "create_defender_detection_rule",
            {
                "display_name": "x",
                "query": _QUERY,
                "alert_title": "x",
                "category": "CommandAndControl",
                "mitre_techniques": ["T1105"],
            },
        ),
        (
            "update_defender_detection_rule",
            {"rule_id": "72", "category": "CommandAndControl", "mitre_techniques": ["T1105"]},
        ),
        ("update_defender_detection_rule", {"rule_id": "72", "alert_title": "Renamed"}),
    ],
    ids=["create", "update-requested", "update-stored"],
)
@pytest.mark.parametrize("first_read_fails", [True, False])
async def test_the_warning_follows_the_read_the_comparison_used(
    monkeypatch: pytest.MonkeyPatch, tool: str, change: dict[str, Any], first_read_fails: bool
) -> None:
    """#7563: one read of the catalogue per validation; a second one could contradict the first."""
    catalogue = {"T1105": frozenset({df._tactic_key("CommandAndControl")})}
    answers = [None, catalogue] if first_read_fails else [catalogue, None]
    reads: list[int] = []

    async def _flaky() -> dict[str, frozenset[str]] | None:
        reads.append(1)
        return answers[len(reads) - 1]

    async def _connected() -> bool:
        return True

    graph = _Graph((200, {"value": []} if tool.startswith("create") else _STORED_BAD))
    executor = _executor(monkeypatch, graph)
    monkeypatch.setattr(df, "_technique_tactics", _flaky)
    monkeypatch.setattr("app.services.stix_extraction.knowledge.attack_connected", _connected)

    answer = await _call(executor, tool, validate=True, **change)

    assert answer.startswith("Applicable"), answer
    assert ("integration could not be read" in answer) is first_read_fails
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_a_refusal_on_stored_mitre_data_says_it_was_not_in_the_request(monkeypatch):
    error = {"error": {"code": "BadRequest", "message": "MITRE properties are invalid"}}
    graph = _Graph((200, _STORED_BAD), (400, error))
    executor = _executor(monkeypatch, graph)

    async def _unavailable():
        return None

    monkeypatch.setattr(df, "_technique_tactics", _unavailable)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", alert_title="Renamed")

    assert answer.startswith("Error") and "not part of this request" in answer
    assert "mitre_techniques" in answer


@pytest.mark.asyncio
async def test_the_rule_read_shows_the_stored_tactics(monkeypatch):
    graph = _Graph((200, _STORED_BAD))
    executor = _executor(monkeypatch, graph)

    got = await _call(executor, "get_defender_detection_rule", rule_id="72")

    assert "T1059.001" in got and "tactics: commandAndControl" in got
