"""#5968: update mode of ``create_opencti_indicators_from_collected`` patches the derived rules.

Matched by ``source_indicator_ids`` (the default), an update item used to
patch the source indicators themselves: a repair overwrote the names,
descriptions and markings of the original CTI indicators, and a pattern patch
that failed left the item half applied with the marking floor added anyway.
The targets are now the Indicators ``derived-from`` (or legacy ``related-to``)
those sources, each item is validated before its first write, and markings
are added only when every field write succeeded. Pinned against a stubbed
``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti.collected_writes import looks_like_stix_pattern, stix_pattern_problem
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"
KQL = 'DeviceProcessEvents | where FileName == "evil.exe"'

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
AMBER_STRICT = {
    "id": "m-amber-strict",
    "standard_id": "",
    "definition": "TLP:AMBER+STRICT",
    "definition_type": "TLP",
    "x_opencti_order": 3,
}


class _Graph:
    """A stub OpenCTI: indicators by id, derived-from links rule -> source, every write recorded."""

    def __init__(
        self,
        indicators: dict[str, dict[str, Any]],
        derived: list[tuple[str, str, str]] | None = None,
        container: list[str] | None = None,
        refuse_fields: set[str] | None = None,
    ) -> None:
        self.indicators = indicators
        self.derived = derived or []
        self.container = container
        self.refuse_fields = refuse_fields or set()
        self.patches: list[tuple[str, str]] = []
        self.markings: list[tuple[str, str]] = []
        self.links: list[dict[str, Any]] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": n} for n in (CLEAR, AMBER_STRICT)]}}, None
        if "ObjectMarkings" in query:
            ids = variables["filters"]["filters"][0]["values"]
            edges = [
                {"node": {"id": i, "objectMarking": self.indicators[i].get("marking", [])}}
                for i in ids
                if i in self.indicators
            ]
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "RulesDerivedFrom" in query:
            edges = [
                {
                    "node": {
                        "relationship_type": kind,
                        "from": {
                            "id": rule,
                            "entity_type": "Indicator",
                            "name": self.indicators[rule]["name"],
                            "pattern_type": self.indicators[rule]["pattern_type"],
                        },
                        "to": {"id": source},
                    }
                }
                for rule, kind, source in self.derived
                if source in variables["toId"] and kind in variables["types"]
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "ContainerMarkings" in query:
            return {"container": {"id": variables["id"], "objectMarking": [CLEAR]}}, None
        if "ContainerIndicators" in query:
            edges = [{"node": {"id": i}} for i in self.container or []]
            return {"container": {"id": variables["id"], "objects": {"edges": edges}}}, None
        if "RuleTargets" in query:
            ids = variables["filters"]["filters"][0]["values"]
            edges = [
                {"node": {"id": i, "entity_type": "Indicator", **self.indicators[i]}}
                for i in ids
                if i in self.indicators
            ]
            return {"stixCoreObjects": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "RuleLinks" in query:
            (rule_id,) = variables["fromId"]
            edges = [
                {"node": {"id": f"rel-{s}", "relationship_type": k, "to": {"id": s}}}
                for r, k, s in self.derived
                if r == rule_id
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "SourceConfidence" in query:
            return {}, None
        if "LinkRule" in query:
            self.links.append(variables["input"])
            return {"stixCoreRelationshipAdd": {"id": f"rel-new-{len(self.links)}"}}, None
        if "RefTarget" in query:
            node = {"id": variables["id"], "entity_type": "Indicator", "parent_types": ["Stix-Core-Object"]}
            return {"stixObjectOrStixRelationship": node}, None
        if "AddMarking" in query:
            self.markings.append((variables["id"], variables["input"]["toId"]))
            return {"stixCoreObjectEdit": {"relationAdd": {"id": "x"}}}, None
        if "fieldPatch" in query:
            field = variables["input"][0]["key"]
            if field in self.refuse_fields:
                return {}, "Error: INCORRECT_INDICATOR_FORMAT"
            self.patches.append((variables["id"], field))
            return {"stixDomainObjectEdit": {"fieldPatch": {"id": variables["id"], "entity_type": "Indicator"}}}, None
        return {}, None


def _handler(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> Any:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    # Live writes: the draft gate is not under test here (it wraps the handler).
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _source_and_rule(**rule: Any) -> dict[str, dict[str, Any]]:
    return {
        "S": {"name": "evil.exe hash", "pattern_type": "stix", "marking": [CLEAR]},
        "R": {"name": "old rule name", "pattern_type": "kql", "marking": [CLEAR], **rule},
    }


@pytest.mark.asyncio
async def test_only_the_derived_rule_is_patched_and_the_source_is_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(_source_and_rule(), derived=[("R", "derived-from", "S")])
    item = {"source_indicator_ids": ["S"], "name": "n", "pattern": KQL}
    answer = await _handler(monkeypatch, graph)(
        items=[item], mode="update", object_marking=["TLP:AMBER+STRICT"], indicates_ids=["M"]
    )
    assert graph.patches == [("R", "name"), ("R", "pattern")]
    assert [m for m in graph.markings if m[0] == "S"] == []
    assert ("R", "m-amber-strict") in graph.markings
    assert all(link["fromId"] == "R" for link in graph.links)
    assert "[0] updated R (old rule name, kql)" in answer


@pytest.mark.asyncio
async def test_a_legacy_related_to_rule_is_found_too(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(_source_and_rule(), derived=[("R", "related-to", "S")])
    answer = await _handler(monkeypatch, graph)(
        items=[{"source_indicator_ids": ["S"], "name": "n"}], mode="update", link_sources=False
    )
    assert graph.patches == [("R", "name")]
    assert "updated 1" in answer


@pytest.mark.asyncio
async def test_no_derived_rule_fails_the_item_with_zero_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(_source_and_rule())
    item = {"source_indicator_ids": ["S"], "name": "n", "pattern": KQL}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", object_marking=["TLP:AMBER+STRICT"])
    assert graph.patches == [] and graph.markings == [] and graph.links == []
    assert "[0] failed: no rule derived from S; nothing written" in answer
    assert "failed 1" in answer


@pytest.mark.asyncio
async def test_a_failed_pattern_patch_adds_no_marking_and_names_the_fields_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph(_source_and_rule(), derived=[("R", "derived-from", "S")], refuse_fields={"pattern"})
    item = {"source_indicator_ids": ["S"], "name": "n", "description": "d", "pattern": KQL}
    answer = await _handler(monkeypatch, graph)(
        items=[item], mode="update", object_marking=["TLP:AMBER+STRICT"], indicates_ids=["M"]
    )
    assert graph.patches == [("R", "name"), ("R", "description")]
    assert graph.markings == [] and graph.links == []
    assert "[0] R (old rule name, kql) pattern failed: " in answer
    assert "fields written before it: name, description; markings and links not written" in answer


@pytest.mark.asyncio
async def test_a_non_stix_pattern_on_a_stix_rule_is_refused_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(_source_and_rule(pattern_type="stix"), derived=[("R", "derived-from", "S")])
    item = {"source_indicator_ids": ["S"], "name": "n", "pattern": KQL}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", object_marking=["TLP:CLEAR"])
    assert graph.patches == [] and graph.markings == []
    assert "R (old rule name, stix) is a stix indicator and the item carries a pattern that is not STIX" in answer


@pytest.mark.asyncio
async def test_several_rules_pick_the_matching_pattern_type_else_fail_listing_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    indicators = {
        **_source_and_rule(),
        "R2": {"name": "spl rule", "pattern_type": "spl", "marking": [CLEAR]},
    }
    derived = [("R", "derived-from", "S"), ("R2", "derived-from", "S")]
    graph = _Graph(indicators, derived=derived)
    handler = _handler(monkeypatch, graph)
    item = {"source_indicator_ids": ["S"], "name": "n"}
    answer = await handler(items=[item], mode="update", pattern_type="kql", link_sources=False)
    assert graph.patches == [("R", "name")]
    assert "[0] updated R (old rule name, kql)" in answer
    graph.patches.clear()
    answer = await handler(items=[item], mode="update", link_sources=False)
    assert graph.patches == []
    assert "several rules derived from S, none chosen by pattern_type: R (old rule name, kql); R2 (spl rule, spl)" in (
        answer
    )


@pytest.mark.asyncio
async def test_the_rule_derived_from_every_source_of_the_item_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    indicators = {
        **_source_and_rule(),
        "S2": {"name": "second source", "pattern_type": "stix", "marking": [CLEAR]},
        "R-one": {"name": "one source only", "pattern_type": "kql", "marking": [CLEAR]},
    }
    derived = [("R", "derived-from", "S"), ("R", "derived-from", "S2"), ("R-one", "derived-from", "S")]
    graph = _Graph(indicators, derived=derived)
    answer = await _handler(monkeypatch, graph)(
        items=[{"source_indicator_ids": ["S", "S2"], "name": "n"}], mode="update", link_sources=False
    )
    assert graph.patches == [("R", "name")]
    assert "updated 1" in answer


@pytest.mark.asyncio
async def test_container_id_narrows_the_derived_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    indicators = {
        **_source_and_rule(),
        "R-other": {"name": "elsewhere", "pattern_type": "kql", "marking": [CLEAR]},
    }
    derived = [("R", "derived-from", "S"), ("R-other", "derived-from", "S")]
    graph = _Graph(indicators, derived=derived, container=["R"])
    answer = await _handler(monkeypatch, graph)(
        items=[{"source_indicator_ids": ["S"], "name": "n"}],
        mode="update",
        container_id="draft-grouping",
        object_marking=["TLP:CLEAR"],
        link_sources=False,
    )
    assert graph.patches == [("R", "name")]
    assert "updated R (old rule name, kql)" in answer


@pytest.mark.asyncio
async def test_a_named_rule_id_is_patched_as_named(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(_source_and_rule(), derived=[("R", "derived-from", "S")])
    item = {"rule_id": "R", "source_indicator_ids": ["S"], "name": "n"}
    answer = await _handler(monkeypatch, graph)(items=[item], mode="update", match_field="rule_id", link_sources=False)
    assert graph.patches == [("R", "name")]
    assert "[0] updated R (old rule name, kql)" in answer


def test_stix_pattern_problem() -> None:
    stix_rule = [{"id": "R", "name": "r", "pattern_type": "stix"}]
    assert looks_like_stix_pattern("[file:hashes.MD5 = 'x']")
    assert not looks_like_stix_pattern(KQL)
    grouped = "([a:b = 'c'] OR [d:e = 'f']) WITHIN 5 SECONDS"
    assert looks_like_stix_pattern(grouped)
    assert looks_like_stix_pattern("( ([file:name = 'a']) )")
    assert not looks_like_stix_pattern("(DeviceProcessEvents | take 1)")
    assert stix_pattern_problem(stix_rule, grouped, "") == ""
    assert stix_pattern_problem(stix_rule, "[file:name = 'a']", "") == ""
    assert stix_pattern_problem(stix_rule, "", "") == ""
    assert "a kql pattern" in stix_pattern_problem(stix_rule, "[file:name = 'a']", "kql")
    assert stix_pattern_problem([{"id": "R", "pattern_type": "kql"}], KQL, "kql") == ""
