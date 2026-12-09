"""#3918: OpenCTI reads by id stay within the armor's limit of 2 calls per root field.

``_object_markings`` read up to 50 ids per document, one
``stixObjectOrStixRelationship(id:)`` alias each; OpenCTI's GraphQL armor
rejects a document with more than 2 calls of one root field, so every batch
failed and a large draft kept a deterministic remainder of unread references.
The markings, the source confidences and the dashboard id check now read with
ONE list root field per document, the ids as one variable. Pinned against a
stubbed ``_graphql`` that applies the armor rule (never real HTTP).
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
_ROOT_CALL = re.compile(r"(?:\w+\s*:\s*)?(\w+)\s*\(")


def _root_fields(query: str) -> list[str]:
    """The root fields a document calls (the fields with arguments at depth 1)."""
    body = query[query.index("{") + 1 :]
    depth, roots, start = 0, [], 0
    for pos, char in enumerate(body):
        if char == "{":
            if depth == 0 and (match := _ROOT_CALL.search(body[start:pos])):
                roots.append(match.group(1))
            depth += 1
        elif char == "}":
            depth -= 1
            start = pos + 1
    return roots


def _armor(query: str) -> str | None:
    """The error OpenCTI's GraphQL armor answers, or None when the document passes."""
    for root in set(roots := _root_fields(query)):
        if roots.count(root) > 2:
            return (
                f"GraphQL error: Allowed number of calls for Query->{root} has been exceeded (max: 2)"
                " [GRAPHQL_VALIDATION_FAILED]"
            )
    return None


class _ArmoredGraph:
    """A stub OpenCTI enforcing the call limit, answering list reads by ids page by page."""

    def __init__(self, objects: dict[str, dict[str, Any]], page_size: int = 1000) -> None:
        self.objects = objects
        self.page_size = page_size
        self.reads: list[str] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if err := _armor(query):
            return {}, err
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": CLEAR}]}}, None
        if "DraftMarkings" in query:
            return self.draft, None
        if "indicatorAdd" in query:
            return {"indicatorAdd": {"id": "created-1", "name": variables["input"]["name"]}}, None
        for root in ("stixObjectOrStixRelationships", "stixCoreObjects"):
            if f"{root}(" in query:
                self.reads.append(root)
                ids = variables["filters"]["filters"][0]["values"]
                wanted = {i.lower() for i in ids}
                hits = [
                    n
                    for n in self.objects.values()
                    if {str(n.get(k, "")).lower() for k in ("id", "standard_id")} & wanted
                ]
                offset = int(variables.get("after") or 0)
                page = hits[offset : offset + min(self.page_size, variables["first"])]
                end = offset + len(page)
                info = {"hasNextPage": end < len(hits), "endCursor": str(end)}
                return {root: {"edges": [{"node": n} for n in page], "pageInfo": info}}, None
        return {}, None

    draft: dict[str, Any] = {}


def _draft(members: list[str]) -> dict[str, Any]:
    return {
        "draftWorkspaceEntities": {
            "pageInfo": {"hasNextPage": False},
            "edges": [
                {
                    "node": {
                        "id": "grouping-1",
                        "objectMarking": [CLEAR],
                        "objects": {"edges": [{"node": {"id": m}} for m in members]},
                    }
                }
            ],
        },
        "draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []},
    }


def _tools(monkeypatch: pytest.MonkeyPatch, graph: _ArmoredGraph) -> dict[str, Any]:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers


def test_the_stub_rejects_three_calls_of_one_root_field() -> None:
    three = "query Q { a: x(id: 1) { id } b: x(id: 2) { id } c: x(id: 3) { id } }"
    assert "Allowed number of calls for Query->x" in (_armor(three) or "")
    assert _armor("query Q { a: x(id: 1) { id y(first: 1) { id } } b: x(id: 2) { id } }") is None


@pytest.mark.asyncio
async def test_a_draft_of_120_members_reads_every_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"obj-{n}" for n in range(120)]
    graph = _ArmoredGraph({i: {"id": i, "standard_id": f"x--{i}", "objectMarking": [CLEAR]} for i in ids})
    graph.draft = _draft(ids)
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Allowed number of calls" not in answer
    assert "not read" not in answer and "Partial check" not in answer
    # O(N / page size) reads, never one per reference: 120 ids in 2 chunks.
    assert graph.reads.count("stixObjectOrStixRelationships") == 2


@pytest.mark.asyncio
async def test_a_reference_named_by_its_standard_id_is_matched(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _ArmoredGraph({"x--a": {"id": "internal-a", "standard_id": "x--a", "objectMarking": [CLEAR]}})
    answer = await _tools(monkeypatch, graph)["create_opencti_note"](
        content="c", object_ids=["X--A", "gone"], object_marking=["TLP:CLEAR"]
    )
    assert "markings of 1 source(s) not read: not found: 1 (gone)" in answer


@pytest.mark.asyncio
async def test_pages_are_followed_when_one_answer_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"obj-{n}" for n in range(30)]
    graph = _ArmoredGraph({i: {"id": i, "objectMarking": [CLEAR]} for i in ids}, page_size=10)
    graph.draft = _draft(ids)
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "not read" not in answer
    assert graph.reads.count("stixObjectOrStixRelationships") == 3


@pytest.mark.asyncio
async def test_source_confidences_of_many_sources_read_in_one_list_query(monkeypatch: pytest.MonkeyPatch) -> None:
    sources = [f"src-{n}" for n in range(40)]
    graph = _ArmoredGraph({s: {"id": s, "confidence": 70 - (n % 3) * 10} for n, s in enumerate(sources)})
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    item = {"name": "r", "pattern": "title: r", "source_indicator_ids": sources}
    answer = await executor._handlers["create_opencti_indicators_from_collected"](items=[item], pattern_type="sigma")
    assert "Allowed number of calls" not in answer
    assert "confidence 50 (inherited, min of 40 sources)" in answer
    assert graph.reads.count("stixCoreObjects") == 1


@pytest.mark.asyncio
async def test_dashboard_ids_verified_in_one_list_query(monkeypatch: pytest.MonkeyPatch) -> None:
    present = [f"intrusion-set--{n:08d}-0000-0000-0000-000000000000" for n in range(10)]
    graph = _ArmoredGraph({sid: {"id": f"i-{n}", "standard_id": sid} for n, sid in enumerate(present)})
    absent = "intrusion-set--deadbeef-0000-0000-0000-000000000000"
    # The verifier is internal: drive it through the import tool's rejection.
    verify = _tools(monkeypatch, graph)["import_opencti_dashboard"]
    widget = "11111111-1111-1111-1111-111111111111"
    dashboard = {
        "name": "D",
        "description": "",
        "widgets": {
            widget: {
                "id": widget,
                "layout": {"i": widget, "w": 4, "h": 4, "x": 0, "y": 0},
                "dataSelection": [
                    {
                        "filters": {
                            "mode": "and",
                            "filters": [
                                {"key": "regardingOf", "values": [{"key": "id", "values": [*present, absent]}]}
                            ],
                            "filterGroups": [],
                        }
                    }
                ],
            }
        },
    }
    answer = await verify(dashboard_json=json.dumps(dashboard), raw_widgets=True)
    assert "Allowed number of calls" not in answer
    assert absent in answer
    assert not any(sid in answer for sid in present)
    assert graph.reads.count("stixCoreObjects") == 1
