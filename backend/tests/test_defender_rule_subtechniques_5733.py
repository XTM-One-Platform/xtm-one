"""#5733: a sub-technique goes under its parent in ``alertTemplate.tactics``.

Defender validates ``technique`` as a parent technique id and refuses T1071.001 there, even under
the right tactic; the sub-technique belongs in ``subTechniques`` of its parent entry.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from tests.test_defender_detection_rules import _QUERY, _STORED_RULE, _call, _executor, _Graph


def test_a_parent_and_its_sub_technique_make_one_entry():
    assert df._mitre_tactics("CommandAndControl", ["T1071", "T1071.001"]) == [
        {"tactic": "CommandAndControl", "techniques": [{"technique": "T1071", "subTechniques": ["T1071.001"]}]}
    ]


def test_a_sub_technique_alone_is_sent_under_its_parent():
    assert df._mitre_tactics("CommandAndControl", ["T1071.001"]) == [
        {"tactic": "CommandAndControl", "techniques": [{"technique": "T1071", "subTechniques": ["T1071.001"]}]}
    ]


def test_ids_are_grouped_by_parent_in_order_and_deduplicated():
    assert df._mitre_tactics("CommandAndControl", ["T1105", "T1071.001", "T1071.004", "T1071.001", " ", "T1105"]) == [
        {
            "tactic": "CommandAndControl",
            "techniques": [
                {"technique": "T1105"},
                {"technique": "T1071", "subTechniques": ["T1071.001", "T1071.004"]},
            ],
        }
    ]


def test_no_category_sends_no_tactics():
    assert df._mitre_tactics("", ["T1071.001"]) == []


def test_round_trip_through_the_stored_reader_gives_back_the_ids():
    tactics = df._mitre_tactics("CommandAndControl", ["T1105", "T1071.001", "T1071.004"])
    assert df._stored_techniques({"tactics": tactics}) == ["T1105", "T1071", "T1071.001", "T1071.004"]


@pytest.mark.asyncio
async def test_create_sends_the_sub_technique_under_its_parent(monkeypatch):
    graph = _Graph((201, {"id": "75"}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "create_defender_detection_rule",
        display_name="x",
        query=_QUERY,
        alert_title="x",
        category="CommandAndControl",
        mitre_techniques=["T1071.001"],
    )

    assert "id: 75" in answer
    template = graph.calls[0]["json"]["detectionAction"]["alertTemplate"]
    assert template["tactics"] == [
        {"tactic": "CommandAndControl", "techniques": [{"technique": "T1071", "subTechniques": ["T1071.001"]}]}
    ]
    assert template["mitreTechniques"] == ["T1071.001"]


@pytest.mark.asyncio
async def test_update_sends_the_sub_techniques_under_their_parent(monkeypatch):
    stored: dict[str, Any] = {
        **_STORED_RULE,
        "detectionAction": {
            **_STORED_RULE["detectionAction"],
            "alertTemplate": {**_STORED_RULE["detectionAction"]["alertTemplate"], "category": "CommandAndControl"},
        },
    }
    graph = _Graph((200, stored), (200, {}))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor,
        "update_defender_detection_rule",
        rule_id="72",
        mitre_techniques=["T1105", "T1071.001", "T1071.004"],
        category="CommandAndControl",
    )

    assert "updated" in answer
    patch = next(c for c in graph.calls if c["method"] == "patch")
    template = patch["json"]["detectionAction"]["alertTemplate"]
    assert template["tactics"] == [
        {
            "tactic": "CommandAndControl",
            "techniques": [
                {"technique": "T1105"},
                {"technique": "T1071", "subTechniques": ["T1071.001", "T1071.004"]},
            ],
        }
    ]
