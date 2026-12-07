"""#3520: the provenance links of ``create_opencti_indicators_from_collected`` take the rule's confidence.

The ``derived-from`` / ``indicates`` relationships written for a rule (#3457)
carried no confidence, so OpenCTI stored them at the writing account's maximum
while the rule itself had its resolved confidence (#3366). Each link now
carries the rule's confidence: in create mode the one the indicator was
written with, in update mode the given one, else the target indicator's
stored confidence. Pinned against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"


class _Graph:
    """A stub OpenCTI: indicators created, links written, confidences read from *stored*."""

    def __init__(
        self, stored: dict[str, int] | None = None, existing_links: list[dict[str, Any]] | None = None
    ) -> None:
        self.stored = dict(stored or {})
        self.indicators: list[dict[str, Any]] = []
        self.links: list[dict[str, Any]] = []
        self.reads: list[str] = []
        self.existing_links = list(existing_links or [])
        self.lowered: list[tuple[str, Any]] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        if "indicatorAdd" in query:
            self.indicators.append(variables["input"])
            rule_id = f"rule-{len(self.indicators)}"
            return {"indicatorAdd": {"id": rule_id, "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            edges: list[dict[str, Any]] = []
            for ident in variables["filters"]["filters"][0]["values"]:
                self.reads.append(ident)
                if (value := self.stored.get(ident)) is not None:
                    edges.append({"node": {"id": ident, "confidence": value}})
            return {"stixCoreObjects": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "LinkRule" in query:
            self.links.append(variables["input"])
            return {"stixCoreRelationshipAdd": {"id": f"rel-{len(self.links)}"}}, None
        if "RuleLinks" in query:
            return {"stixCoreRelationships": {"edges": [{"node": n} for n in self.existing_links]}}, None
        if "LowerLinkConfidence" in query:
            self.lowered.append((variables["id"], variables["input"]))
            return {"stixCoreRelationshipEdit": {"fieldPatch": {"id": variables["id"]}}}, None
        if "fieldPatch" in query:
            return {"stixDomainObjectEdit": {"fieldPatch": {"id": variables["id"], "entity_type": "Indicator"}}}, None
        return {}, "Error: not stubbed"


def _handler(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> Any:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    # Live writes: the draft gate is not under test here (it wraps the handler).
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _link_confidences(graph: _Graph, rule_id: str) -> list[Any]:
    return [link.get("confidence", "absent") for link in graph.links if link["fromId"] == rule_id]


@pytest.mark.asyncio
async def test_call_confidence_reaches_every_link(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "source_indicator_ids": ["A", "B"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", confidence=50, indicates_ids=["M"])
    assert _link_confidences(graph, "rule-1") == [50, 50, 50]
    assert "links: 3 created / 0 failed (confidence 50)" in answer


@pytest.mark.asyncio
async def test_item_confidence_wins_for_the_indicator_and_its_links(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "confidence": 60, "source_indicator_ids": ["A"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", confidence=50, indicates_ids=["M"])
    assert graph.indicators[0]["confidence"] == 60
    assert _link_confidences(graph, "rule-1") == [60, 60]
    assert "(confidence 60)" in answer


@pytest.mark.asyncio
async def test_inherited_minimum_of_the_sources_reaches_the_links(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(stored={"A": 40, "B": 70})
    items = [{"name": "r", "pattern": "p", "source_indicator_ids": ["A", "B"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", indicates_ids=["M"])
    assert graph.indicators[0]["confidence"] == 40
    assert _link_confidences(graph, "rule-1") == [40, 40, 40]
    assert "links: 3 created / 0 failed (confidence 40)" in answer


@pytest.mark.asyncio
async def test_no_confidence_anywhere_leaves_the_links_unset_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    items = [{"name": "r", "pattern": "p", "source_indicator_ids": ["A"]}]
    answer = await _handler(monkeypatch, graph)(items=items, pattern_type="sigma", indicates_ids=["M"])
    assert "confidence" not in graph.indicators[0]
    assert _link_confidences(graph, "rule-1") == ["absent", "absent"]
    assert "(confidence unset, OpenCTI default)" in answer


@pytest.mark.asyncio
async def test_update_mode_given_confidence_reaches_the_added_links(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(stored={"rule-x": 90})
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["A"]}
    answer = await _handler(monkeypatch, graph)(
        items=[item], mode="update", match_field="rule_ids", confidence=55, indicates_ids=["M"]
    )
    assert _link_confidences(graph, "rule-x") == [55, 55]
    assert "rule-x" not in graph.reads
    assert "(confidence 55)" in answer


@pytest.mark.asyncio
async def test_update_mode_without_confidence_uses_the_stored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(stored={"rule-x": 35})
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["A"]}
    answer = await _handler(monkeypatch, graph)(
        items=[item], mode="update", match_field="rule_ids", indicates_ids=["M"]
    )
    assert _link_confidences(graph, "rule-x") == [35, 35]
    assert graph.reads == ["rule-x"]
    assert "links: 2 created / 0 failed, 0 already present (confidence 35)" in answer


def _existing(rel_id: str, kind: str, target: str, confidence: int | None) -> dict[str, Any]:
    return {"id": rel_id, "confidence": confidence, "relationship_type": kind, "to": {"id": target}}


@pytest.mark.asyncio
async def test_update_mode_lowers_existing_links_above_the_rule_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph(
        existing_links=[
            _existing("rel-a", "derived-from", "A", 100),
            _existing("rel-m", "indicates", "M", 30),
            _existing("rel-n", "indicates", "N", None),
        ]
    )
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["A"]}
    answer = await _handler(monkeypatch, graph)(
        items=[item], mode="update", match_field="rule_ids", confidence=50, indicates_ids=["M"]
    )
    assert graph.links == []
    assert graph.lowered == [("rel-a", [{"key": "confidence", "value": ["50"]}])]
    assert (
        "links: 0 created / 0 failed, 2 already present, 1 lowered to the rule's confidence (confidence 50)" in answer
    )


@pytest.mark.asyncio
async def test_update_mode_without_any_confidence_lowers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(existing_links=[_existing("rel-a", "derived-from", "A", 100)])
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["A"]}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", match_field="rule_ids")
    assert graph.lowered == []
    assert "(confidence unset, OpenCTI default)" in answer


@pytest.mark.asyncio
async def test_update_mode_never_lowers_a_related_to_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(existing_links=[_existing("rel-r", "related-to", "B", 100)])
    item = {"pattern": "p", "rule_ids": ["rule-x"], "source_indicator_ids": ["B"]}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", match_field="rule_ids", confidence=50)
    assert graph.links == []
    assert graph.lowered == []
    assert "lowered to the rule's confidence" not in answer
