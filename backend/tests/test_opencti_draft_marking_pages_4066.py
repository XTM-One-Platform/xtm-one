"""#4066: the draft marking check reads every page of a draft and names what it could not read.

The check read one page of 500 entities and 500 relationships and answered
``Only the first 500 ...`` for any larger draft, so a draft of 957 objects could
never get a full pass. It now follows ``endCursor`` on entities, relationships
and container members until ``hasNextPage`` is false, one root field per
document (the #3918 armor rule), and a part still cut short (a page error, the
bound, the deadline) is named with its reason. Pinned against a stubbed
``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
RED = {"id": "m-red", "standard_id": "", "definition": "TLP:RED", "definition_type": "TLP", "x_opencti_order": 4}
PAGE = 500


def _connection(nodes: list[dict[str, Any]], after: str | None, first: int) -> dict[str, Any]:
    start = int(after or 0)
    page = nodes[start : start + first]
    end = start + len(page)
    return {
        "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end), "globalCount": len(nodes)},
        "edges": [{"node": n} for n in page],
    }


class _PagedDraft:
    """A stub OpenCTI holding a draft read page by page, with the call limit of #3918."""

    def __init__(
        self,
        entities: list[dict[str, Any]],
        relationships: list[dict[str, Any]],
        members: dict[str, list[str]] | None = None,
        markings: dict[str, list[dict[str, Any]]] | None = None,
        failing_pages: set[tuple[str, str]] | None = None,
    ) -> None:
        self.entities = entities
        self.relationships = relationships
        self.members = members or {}
        self.markings = markings or {}
        self.failing_pages = failing_pages or set()
        self.calls: list[tuple[str, str | None]] = []

    def _entity(self, node: dict[str, Any], first: int) -> dict[str, Any]:
        out = dict(node)
        if node["id"] in self.members:
            ids = [{"id": m} for m in self.members[node["id"]]]
            out["objects"] = _connection(ids, None, first)
        return out

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        roots = [r for r in ("draftWorkspaceEntities(", "draftWorkspaceRelationships(", "container(") if r in query]
        assert len(roots) <= 1, "one paged root field per document"
        after = variables.get("after")
        first = int(variables.get("first") or PAGE)
        if "DraftMarkingsEntities" in query:
            self.calls.append(("entities", after))
            if ("entities", str(after)) in self.failing_pages:
                return {}, "Timeout on page"
            nodes = [self._entity(n, first) for n in self.entities]
            return {"draftWorkspaceEntities": _connection(nodes, after, first)}, None
        if "DraftMarkingsRelationships" in query:
            self.calls.append(("relationships", after))
            if ("relationships", str(after)) in self.failing_pages:
                return {}, "Timeout on page"
            return {"draftWorkspaceRelationships": _connection(self.relationships, after, first)}, None
        if "DraftMarkingsMembers" in query:
            self.calls.append(("members", after))
            if ("members", str(after)) in self.failing_pages:
                return {}, "Timeout on page"
            ids = [{"id": m} for m in self.members[variables["id"]]]
            return {"container": {"objects": _connection(ids, after, first)}}, None
        if "ObjectMarkings" in query:
            ids = variables["filters"]["filters"][0]["values"]
            edges = [{"node": {"id": i, "standard_id": i, "objectMarking": self.markings.get(i, [CLEAR])}} for i in ids]
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": CLEAR}, {"node": RED}]}}, None
        return {}, None


def _tools(monkeypatch: pytest.MonkeyPatch, graph: _PagedDraft) -> dict[str, Any]:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers


def _entities(count: int, marking: dict[str, Any] = CLEAR) -> list[dict[str, Any]]:
    return [{"id": f"e-{n}", "objectMarking": [marking]} for n in range(count)]


def _relationships(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"r-{n}",
            "relationship_type": "uses",
            "fromId": f"e-{n % 10}",
            "toId": f"e-{(n + 1) % 10}",
            "objectMarking": [CLEAR],
        }
        for n in range(count)
    ]


@pytest.mark.asyncio
async def test_a_draft_of_1200_entities_and_700_relationships_is_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    entities = _entities(1200)
    # An object of page 3 references a TLP:RED object: the downgrade is found.
    entities[1100] = {"id": "e-1100", "objectMarking": [CLEAR]}
    relationships = _relationships(700)
    relationships.append(
        {"id": "r-x", "relationship_type": "related-to", "fromId": "e-1100", "toId": "secret", "objectMarking": [RED]}
    )
    graph = _PagedDraft(entities, relationships, markings={"secret": [RED]})
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert graph.calls.count(("entities", None)) == 1
    assert len([c for c in graph.calls if c[0] == "entities"]) == 3
    assert len([c for c in graph.calls if c[0] == "relationships"]) == 2
    assert "Draft `d-1`: 1901 object(s) checked" in answer
    assert "Only the first" not in answer and "Partial check" not in answer
    assert "e-1100 is marked TLP:CLEAR, lower than secret (TLP:RED)" in answer


@pytest.mark.asyncio
async def test_a_container_of_1200_members_has_every_member_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    members = [f"m-{n}" for n in range(1200)]
    graph = _PagedDraft(
        [{"id": "grouping-1", "objectMarking": [CLEAR]}],
        [],
        members={"grouping-1": members},
        markings={"m-1150": [RED]},
    )
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert [c for c in graph.calls if c[0] == "members"] == [("members", "500"), ("members", "1000")]
    assert "against 1200 reference(s)" in answer
    assert "grouping-1 is marked TLP:CLEAR, lower than m-1150 (TLP:RED)" in answer
    assert "Partial check" not in answer


@pytest.mark.asyncio
async def test_a_failing_member_page_names_the_members_already_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # #4069: the first 500 members came with the entity; the label counts them.
    graph = _PagedDraft(
        [{"id": "grouping-1", "objectMarking": [CLEAR]}],
        [],
        members={"grouping-1": [f"m-{n}" for n in range(1200)]},
        failing_pages={("members", "500")},
    )
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert graph.calls.count(("members", "500")) == 2
    assert "members of grouping-1 after object 500, 700 object(s) left (cursor 500)" in answer
    assert "after object 0" not in answer
    assert "Partial check: 1 part(s) of the draft not read; not a pass." in answer


@pytest.mark.asyncio
async def test_a_page_that_errors_makes_the_check_partial_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedDraft(_entities(1200), [], failing_pages={("entities", "500")})
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    # The failing cursor is retried once, then named with its error and what is left.
    assert graph.calls.count(("entities", "500")) == 2
    assert "Parts of the draft not read, by reason: page not read: Timeout on page: 1" in answer
    assert "entities after object 500, 700 object(s) left (cursor 500)" in answer
    assert "Partial check: 1 part(s) of the draft not read; not a pass." in answer
    assert "no downgrade" not in answer


@pytest.mark.asyncio
async def test_the_bound_stops_the_read_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge, "_DRAFT_CHECK_MAX_OBJECTS", 1000)
    graph = _PagedDraft(_entities(1200), [])
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "bound of 1000 reached: 1 (entities after object 1000, 200 object(s) left (cursor 1000))" in answer
    assert "Partial check" in answer


@pytest.mark.asyncio
async def test_the_deadline_stops_the_read_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(knowledge, "_DRAFT_CHECK_DEADLINE_S", -1.0)
    graph = _PagedDraft(_entities(10), [])
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "deadline of -1 s reached" in answer
    assert "Partial check" in answer and "no downgrade" not in answer


@pytest.mark.asyncio
async def test_a_draft_whose_first_reads_all_fail_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _PagedDraft(_entities(3), [], failing_pages={("entities", "None"), ("relationships", "None")})
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert answer == "Error: could not read draft `d-1`: Timeout on page"
