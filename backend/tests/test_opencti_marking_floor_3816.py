"""#3816: a hunt package's rules and Grouping are never marked lower than their sources.

A hunt package wrote its rules TLP:CLEAR while their descriptions quoted
TLP:AMBER+STRICT relationships: ``create_opencti_indicators_from_collected``
took the call's markings as given. It now raises each rule, per marking type,
to the strictest marking of the objects it derives from or indicates (never
lowers it) and names the raise; ``add_opencti_to_container`` warns per object
stricter than its container; the seeded Threat Hunt Creator carries the rule.
Pinned against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti.markings import marking_floor, stricter_than
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
AMBER_STRICT = {
    "id": "m-amber-strict",
    "standard_id": "",
    "definition": "TLP:AMBER+STRICT",
    "definition_type": "TLP",
    "x_opencti_order": 3,
}
RED = {"id": "m-red", "standard_id": "", "definition": "TLP:RED", "definition_type": "TLP", "x_opencti_order": 4}
PAP_GREEN = {
    "id": "m-pap",
    "standard_id": "",
    "definition": "PAP:GREEN",
    "definition_type": "PAP",
    "x_opencti_order": 2,
}


class _Graph:
    """A stub OpenCTI: markings per object id, indicators created, markings added, container adds."""

    def __init__(self, marked: dict[str, list[dict[str, Any]]], links: dict[str, list[str]] | None = None) -> None:
        self.marked = marked
        self.links = links or {}
        self.created: list[dict[str, Any]] = []
        self.added_markings: list[tuple[str, str]] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": n} for n in (CLEAR, AMBER_STRICT, RED)]}}, None
        if "ObjectMarkings" in query:
            ids = variables["filters"]["filters"][0]["values"]
            edges = [
                {"node": {"id": ident, "objectMarking": self.marked[ident]}} for ident in ids if ident in self.marked
            ]
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "ContainerMarkings" in query:
            nodes = self.marked.get(variables["id"])
            return {"container": None if nodes is None else {"id": variables["id"], "objectMarking": nodes}}, None
        if "indicatorAdd" in query:
            self.created.append(variables["input"])
            return {"indicatorAdd": {"id": f"rule-{len(self.created)}", "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            return {}, None
        if "RulesDerivedFrom" in query:
            edges = [
                {"node": {"from": {"id": rule, "entity_type": "Indicator"}, "to": {"id": t}}}
                for rule, targets in self.links.items()
                for t in targets
                if t in variables["toId"]
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "RuleLinks" in query:
            (rule_id,) = variables["fromId"]
            edges = [
                {"node": {"id": f"rel-{t}", "relationship_type": "derived-from", "to": {"id": t}}}
                for t in self.links.get(rule_id, [])
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "RefTarget" in query:
            node = {"id": variables["id"], "entity_type": "Indicator", "parent_types": ["Stix-Core-Object"]}
            return {"stixObjectOrStixRelationship": node}, None
        if "AddMarking" in query:
            self.added_markings.append((variables["id"], variables["input"]["toId"]))
            return {"stixCoreObjectEdit": {"relationAdd": {"id": "x"}}}, None
        if "fieldPatch" in query:
            return {"stixDomainObjectEdit": {"fieldPatch": {"id": variables["id"], "entity_type": "Indicator"}}}, None
        if "AddToContainer" in query:
            return {"stixDomainObjectEdit": {"relationAdd": {"id": "r"}}}, None
        return {}, None


def _tools(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> dict[str, Any]:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    # Live writes: the draft gate is not under test here (it wraps the handler).
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers


def _rule(name: str, *sources: str) -> dict[str, Any]:
    return {"name": name, "pattern": f"title: {name}", "source_indicator_ids": list(sources)}


@pytest.mark.asyncio
async def test_a_rule_takes_the_strictest_source_marking_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"src-strict": [AMBER_STRICT], "src-clear": [CLEAR]})
    handler = _tools(monkeypatch, graph)[TOOL]
    answer = await handler(
        items=[_rule("both", "src-strict", "src-clear"), _rule("clear-only", "src-clear")],
        pattern_type="sigma",
        confidence=50,
        object_marking=["TLP:CLEAR"],
        link_sources=False,
    )
    assert graph.created[0]["objectMarking"] == ["m-clear", "m-amber-strict"]
    assert "marking raised to TLP:AMBER+STRICT (source src-strict)" in answer
    # A rule deriving only from a CLEAR source stays CLEAR.
    assert graph.created[1]["objectMarking"] == ["m-clear"]
    assert answer.count("marking raised") == 1


@pytest.mark.asyncio
async def test_an_indicated_entity_counts_and_a_marking_is_never_lowered(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"src-clear": [CLEAR], "intrusion-set": [AMBER_STRICT]})
    handler = _tools(monkeypatch, graph)[TOOL]
    answer = await handler(
        items=[_rule("r", "src-clear")],
        pattern_type="sigma",
        confidence=50,
        object_marking=["TLP:RED"],
        indicates_ids=["intrusion-set"],
        link_sources=False,
    )
    # RED already above AMBER+STRICT: nothing added, nothing lowered.
    assert graph.created[0]["objectMarking"] == ["m-red"]
    assert "marking raised" not in answer


@pytest.mark.asyncio
async def test_unreadable_source_markings_are_said(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({})
    handler = _tools(monkeypatch, graph)[TOOL]
    answer = await handler(
        items=[_rule("r", "src-gone")], pattern_type="sigma", confidence=50, object_marking=["TLP:CLEAR"]
    )
    assert "markings of 1 source(s) not read: not found: 1 (src-gone)" in answer


@pytest.mark.asyncio
async def test_update_mode_raises_an_existing_clear_rule_to_its_linked_source(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"src-strict": [AMBER_STRICT], "rule-a": [CLEAR]}, links={"rule-a": ["src-strict"]})
    handler = _tools(monkeypatch, graph)[TOOL]
    answer = await handler(
        items=[{"pattern": "title: fixed", "source_indicator_ids": ["src-strict"]}],
        mode="update",
        object_marking=["TLP:CLEAR"],
        link_sources=False,
    )
    assert ("rule-a", "m-amber-strict") in graph.added_markings
    # #5968: the source itself never receives the rule's markings.
    assert not [m for m in graph.added_markings if m[0] == "src-strict"]
    assert "marking raised to TLP:AMBER+STRICT (source src-strict)" in answer


@pytest.mark.asyncio
async def test_a_rule_stricter_than_its_container_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"grouping-1": [CLEAR], "src-strict": [AMBER_STRICT]})
    handler = _tools(monkeypatch, graph)[TOOL]
    answer = await handler(
        items=[_rule("r", "src-strict")],
        pattern_type="sigma",
        confidence=50,
        container_id="grouping-1",
        link_sources=False,
    )
    assert graph.created[0]["objectMarking"] == ["m-clear", "m-amber-strict"]
    assert "[0] warning: TLP:AMBER+STRICT is stricter than container grouping-1 (TLP:CLEAR)" in answer


@pytest.mark.asyncio
async def test_add_to_container_warns_per_object_stricter_than_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"grouping-1": [CLEAR], "rel-strict": [AMBER_STRICT], "ind-clear": [CLEAR]})
    handler = _tools(monkeypatch, graph)["add_opencti_to_container"]
    answer = await handler(container_id="grouping-1", entity_ids=["rel-strict", "ind-clear"])
    assert answer.startswith("Added 2 object(s) to container grouping-1")
    assert "warning: rel-strict is marked TLP:AMBER+STRICT, stricter than container grouping-1 (TLP:CLEAR)" in answer
    assert "ind-clear is marked" not in answer


def test_the_floor_is_per_type_and_never_lowers() -> None:
    raises = marking_floor([CLEAR], {"a": [AMBER_STRICT, PAP_GREEN], "b": [RED]})
    assert sorted((n["definition"], s) for n, s in raises) == [("PAP:GREEN", "a"), ("TLP:RED", "b")]
    assert marking_floor([RED], {"a": [AMBER_STRICT]}) == []
    assert stricter_than([AMBER_STRICT, PAP_GREEN], [CLEAR]) == [(AMBER_STRICT, CLEAR), (PAP_GREEN, None)]
    assert stricter_than([CLEAR], [AMBER_STRICT]) == []


def test_the_hunt_creator_persona_carries_the_marking_floor() -> None:
    persona = (
        Path(knowledge.__file__).resolve().parents[3] / "agents/seed_data/agent_persona/opencti-threat-hunt-creator.md"
    ).read_text(encoding="utf-8")
    assert "carry at least the strictest marking of every source they derive from or cite" in persona
    assert "Never quote a source stricter than the package marking in a rule name or description" in persona
    assert "the markings of every source read" in persona
