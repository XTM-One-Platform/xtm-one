"""#3457: ``create_opencti_indicators_from_collected`` links each rule to its provenance.

A converted rule is linked ``derived-from`` every id of its item's
``source_indicator_ids`` and ``indicates`` every call-level ``indicates_ids``
entity, with the rule's markings; a failed link is reported and never fails
the rule; update mode adds only the missing links. Pinned against a stubbed
``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"


class _Graph:
    """A stub OpenCTI holding the relationships written, failing the links to *refuse*."""

    def __init__(self, refuse: set[str] | None = None) -> None:
        self.links: list[dict[str, Any]] = []
        self.refuse = refuse or set()
        self._ids = iter(range(1, 1000))

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        if "markingDefinitions(" in query:
            node = {"id": "tlp-amber", "standard_id": "", "definition": "TLP:AMBER"}
            return {"markingDefinitions": {"edges": [{"node": node}]}}, None
        if "indicatorAdd" in query:
            return {"indicatorAdd": {"id": f"rule-{next(self._ids)}", "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            return {}, None
        if "LinkRule" in query:
            payload = variables["input"]
            if payload["toId"] in self.refuse:
                return {}, "Error: relation not allowed"
            self.links.append(payload)
            return {"stixCoreRelationshipAdd": {"id": f"rel-{len(self.links)}"}}, None
        if "RuleLinks" in query:
            (rule_id,) = variables["fromId"]
            edges = [
                {"node": {"relationship_type": link["relationship_type"], "to": {"id": link["toId"]}}}
                for link in self.links
                if link["fromId"] == rule_id and link["relationship_type"] in variables["types"]
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "fieldPatch" in query:
            return {"stixDomainObjectEdit": {"fieldPatch": {"id": variables["id"], "entity_type": "Indicator"}}}, None
        return {}, "Error: not stubbed"


def _handler(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> Any:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    # Live writes: the draft gate is not under test here (it wraps the handler).
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _pairs(graph: _Graph, rule_id: str) -> list[tuple[str, str]]:
    return [(link["relationship_type"], link["toId"]) for link in graph.links if link["fromId"] == rule_id]


@pytest.mark.asyncio
async def test_each_rule_derives_from_its_sources_and_indicates_the_threat(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [
        {"name": "r0", "pattern": "title: r0", "source_indicator_ids": ["A", "B"]},
        {"name": "r1", "pattern": "title: r1"},
    ]
    answer = await _handler(monkeypatch, graph)(
        items=items, pattern_type="sigma", confidence=50, indicates_ids=["M", "T1"], object_marking=["tlp-amber"]
    )
    assert _pairs(graph, "rule-1") == [
        ("derived-from", "A"),
        ("derived-from", "B"),
        ("indicates", "M"),
        ("indicates", "T1"),
    ]
    # No sources: no derived-from, the indicated entities still linked.
    assert _pairs(graph, "rule-2") == [("indicates", "M"), ("indicates", "T1")]
    assert all(link["objectMarking"] == ["tlp-amber"] for link in graph.links)
    assert "[0] created rule-1" in answer and "links: 4 created / 0 failed" in answer
    assert "relationships created 6, failed 0" in answer
    assert "relationship ids (add them to the container): rel-1, rel-2" in answer


@pytest.mark.asyncio
async def test_no_source_and_no_indicates_writes_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    answer = await _handler(monkeypatch, graph)(items=[{"name": "r", "pattern": "p"}], pattern_type="sigma")
    assert graph.links == []
    assert "links: none (no source_indicator_ids, no indicates_ids)" in answer
    assert "relationship ids" not in answer


@pytest.mark.asyncio
async def test_a_failed_link_is_reported_and_keeps_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(refuse={"B"})
    items = [{"name": "r", "pattern": "p", "source_indicator_ids": ["A", "B"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", confidence=50)
    assert "created 1" in answer and "[0] created rule-1" in answer
    assert "[0] link derived-from B failed: Error: relation not allowed" in answer
    assert "links: 1 created / 1 failed" in answer
    assert _pairs(graph, "rule-1") == [("derived-from", "A")]


@pytest.mark.asyncio
async def test_link_sources_false_writes_no_relationship(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "source_indicator_ids": ["A"]}]
    answer = await _handler(monkeypatch, graph)(
        items=items, pattern_type="sigma", confidence=50, indicates_ids=["M"], link_sources=False
    )
    assert graph.links == [] and "links:" not in answer and "relationships created" not in answer


@pytest.mark.asyncio
async def test_update_mode_adds_only_the_missing_links(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    graph.links.append({"fromId": "rule-x", "toId": "A", "relationship_type": "related-to"})
    graph.links.append({"fromId": "rule-x", "toId": "M", "relationship_type": "indicates"})
    handler = _handler(monkeypatch, graph)
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["A", "B"]}
    first = await handler(items=[item], mode="update", match_field="rule_ids", indicates_ids=["M", "T1"])
    # A is already related-to (no derived-from twice), M already indicated.
    assert _pairs(graph, "rule-x")[2:] == [("derived-from", "B"), ("indicates", "T1")]
    assert "links: 2 created / 0 failed, 2 already present" in first
    second = await handler(items=[item], mode="update", match_field="rule_ids", indicates_ids=["M", "T1"])
    assert "links: 0 created / 0 failed, 4 already present" in second
    assert len(graph.links) == 4


@pytest.mark.asyncio
async def test_update_matched_by_sources_never_links_a_source_to_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    item = {"pattern": "p", "source_indicator_ids": ["ind-a"]}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", indicates_ids=["M"])
    assert _pairs(graph, "ind-a") == [("indicates", "M")]
    assert "links: 1 created / 0 failed, 0 already present" in answer
