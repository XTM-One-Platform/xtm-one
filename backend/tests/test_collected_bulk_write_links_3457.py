"""#3457: ``create_opencti_indicators_from_collected`` links each rule to its provenance.

A converted rule is linked ``derived-from`` every id of its item's
``source_indicator_ids`` and ``indicates`` every call-level ``indicates_ids``
entity plus its item's own ``indicates_ids`` (#4748), with the rule's markings; a failed link is reported and never fails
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
        if "RulesDerivedFrom" in query:
            edges = [
                {"node": {"from": {"id": link["fromId"], "entity_type": "Indicator"}, "to": {"id": link["toId"]}}}
                for link in self.links
                if link["toId"] in variables["toId"] and link["relationship_type"] in variables["types"]
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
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
async def test_each_rule_indicates_the_call_and_its_own_indicates_ids_4748(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [
        {"name": "r1", "pattern": "p1", "indicates_ids": ["M1", "T1", "IS"]},
        {"name": "r2", "pattern": "p2", "indicates_ids": "T2"},
        {"name": "r3", "pattern": "p3"},
    ]
    answer = await _handler(monkeypatch, graph)(
        items=items, pattern_type="sigma", confidence=50, indicates_ids=["IS"], object_marking=["tlp-amber"]
    )
    # The deduplicated union: IS once though the first item repeats it.
    assert _pairs(graph, "rule-1") == [("indicates", "IS"), ("indicates", "M1"), ("indicates", "T1")]
    assert _pairs(graph, "rule-2") == [("indicates", "IS"), ("indicates", "T2")]
    assert _pairs(graph, "rule-3") == [("indicates", "IS")]
    assert "links: 3 created / 0 failed" in answer and "indicates: 1 call + 2 item" in answer
    assert "indicates: 1 call + 1 item" in answer
    assert "relationships created 6, failed 0" in answer
    # An item without its own list reports no split.
    assert answer.count("indicates: ") == 2


@pytest.mark.asyncio
async def test_item_indicates_ids_read_through_field_map_4748(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "targets": ["M"]}]
    answer = await _handler(monkeypatch, graph)(
        items=items, pattern_type="sigma", confidence=50, field_map={"indicates_ids": "targets"}
    )
    assert _pairs(graph, "rule-1") == [("indicates", "M")]
    assert "indicates: 0 call + 1 item" in answer


@pytest.mark.asyncio
async def test_unlinked_item_indicates_ids_are_named_4748(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "indicates_ids": ["M", "T"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", confidence=50, link_sources=False)
    assert graph.links == []
    assert "item indicates_ids not linked (link_sources false): 2" in answer


@pytest.mark.asyncio
async def test_update_mode_adds_only_the_missing_item_links_4748(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    graph.links.append({"fromId": "rule-x", "toId": "IS", "relationship_type": "indicates"})
    graph.links.append({"fromId": "rule-x", "toId": "M1", "relationship_type": "indicates"})
    handler = _handler(monkeypatch, graph)
    item = {"pattern": "p", "rule_ids": ["rule-x"], "indicates_ids": ["M1", "T1"]}
    first = await handler(items=[item], mode="update", match_field="rule_ids", indicates_ids=["IS"])
    assert _pairs(graph, "rule-x")[2:] == [("indicates", "T1")]
    assert "links: 1 created / 0 failed, 2 already present" in first and "indicates: 1 call + 2 item" in first
    second = await handler(items=[item], mode="update", match_field="rule_ids", indicates_ids=["IS"])
    assert "links: 0 created / 0 failed, 3 already present" in second
    assert len(graph.links) == 3


class _MarkedGraph(_Graph):
    """The link stub, with markings per object id for the marking floor (#3816)."""

    def __init__(self, marked: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__()
        self.marked = marked
        self.created: list[dict[str, Any]] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": n} for n in (_CLEAR, _RED)]}}, None
        if "ObjectMarkings" in query:
            ids = variables["filters"]["filters"][0]["values"]
            edges = [{"node": {"id": i, "objectMarking": self.marked.get(i, [])}} for i in ids]
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "indicatorAdd" in query:
            self.created.append(variables["input"])
        return await super().graphql(client, base_url, headers, query, variables)


_CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
_RED = {"id": "m-red", "standard_id": "", "definition": "TLP:RED", "definition_type": "TLP", "x_opencti_order": 4}


@pytest.mark.asyncio
async def test_a_stricter_item_target_raises_the_rule_marking_4748(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _MarkedGraph({"IS": [_CLEAR], "M-red": [_RED]})
    items = [
        {"name": "r1", "pattern": "p1", "indicates_ids": ["M-red"]},
        {"name": "r2", "pattern": "p2"},
    ]
    answer = await _handler(monkeypatch, graph)(
        items=items, pattern_type="sigma", confidence=50, indicates_ids=["IS"], object_marking=["TLP:CLEAR"]
    )
    assert graph.created[0]["objectMarking"] == ["m-clear", "m-red"]
    assert "marking raised to TLP:RED (source M-red)" in answer
    # The neighbour without the stricter target stays CLEAR.
    assert graph.created[1]["objectMarking"] == ["m-clear"]


@pytest.mark.asyncio
async def test_update_matched_by_sources_links_the_derived_rule_never_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5968: matched by its sources, the item updates the rule derived from them."""
    graph = _Graph()
    graph.links.append({"fromId": "rule-r", "toId": "ind-a", "relationship_type": "derived-from"})
    item = {"pattern": "p", "source_indicator_ids": ["ind-a"]}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", indicates_ids=["M"])
    assert _pairs(graph, "rule-r") == [("derived-from", "ind-a"), ("indicates", "M")]
    assert _pairs(graph, "ind-a") == []
    assert "links: 1 created / 0 failed, 1 already present" in answer
