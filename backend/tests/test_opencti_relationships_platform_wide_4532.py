"""list_opencti_relationships reads the whole platform; list_opencti_entities refuses relationship types (#4532).

``list_opencti_relationships`` used to require ``entity_id`` and always sent
``fromOrToId``: a platform-wide audit (relationships by creator, with or
without ``start_time``) had no read. ``list_opencti_entities`` queried
``stixDomainObjects`` with a relationship type, which OpenCTI ignores, and
answered every domain object instead.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.opencti import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

_FILTERS = {
    "mode": "and",
    "filters": [
        {"key": "creator_id", "values": ["user-1"]},
        {"key": "start_time", "operator": "gt", "values": ["1970-01-01T00:00:00Z"]},
    ],
    "filterGroups": [],
}


def _rel(index: int) -> dict[str, Any]:
    return {
        "id": f"rel-{index}",
        "relationship_type": "uses",
        "start_time": "2026-01-01T00:00:00Z",
        "stop_time": None,
        "confidence": 75,
        "created_at": "2026-02-01T00:00:00Z",
        "creators": [{"id": "user-1", "name": "Analyst"}],
        "from": {"id": f"from-{index}", "entity_type": "Intrusion-Set", "name": "APT"},
        "to": {"id": f"to-{index}", "entity_type": "Malware", "name": "Mal"},
    }


_PAGES = {
    None: {"edges": [{"node": _rel(1)}, {"node": _rel(2)}], "pageInfo": {"endCursor": "c2", "hasNextPage": True, "globalCount": 3}},
    "c2": {"edges": [{"node": _rel(3)}], "pageInfo": {"endCursor": "c3", "hasNextPage": False, "globalCount": 3}},
}  # fmt: skip


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    variables = body.get("variables") or {}
    query = body.get("query") or ""
    if "stixDomainObjects" in query:
        return {"data": {"stixDomainObjects": {"edges": [], "pageInfo": {"globalCount": 286050}}}}
    if "edges" not in query:
        with_start = any(f.get("key") == "start_time" for f in (variables.get("filters") or {}).get("filters", []))
        return {"data": {"stixCoreRelationships": {"pageInfo": {"globalCount": 120 if with_start else 450}}}}
    return {"data": {"stixCoreRelationships": _PAGES[variables.get("after")]}}


async def _call(tool: str, arguments: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    executor = CallableToolExecutor()
    build_tools("https://octi.test||static-token", executor)
    sent: list[dict[str, Any]] = []

    async def _fake(self: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        sent.append(body)
        return httpx.Response(200, json=_answer(body), request=httpx.Request("POST", url))

    with patch.object(httpx.AsyncClient, "request", _fake):
        result = await executor.execute_tool(ToolCall(id="1", name=tool, arguments=arguments))
    return result, sent


@pytest.mark.asyncio
async def test_count_only_answers_the_total_in_one_call_without_an_entity() -> None:
    with_start, sent = await _call("list_opencti_relationships", {"count_only": True, "filters": json.dumps(_FILTERS)})
    assert len(sent) == 1
    variables = sent[0]["variables"]
    assert "fromOrToId" not in variables
    assert variables["filters"] == _FILTERS
    assert "edges" not in sent[0]["query"]
    assert with_start.structured == {"count": 120}
    assert "120 relationship(s)" in str(with_start.content)

    without = {**_FILTERS, "filters": _FILTERS["filters"][:1]}
    larger, _ = await _call("list_opencti_relationships", {"count_only": True, "filters": json.dumps(without)})
    assert larger.structured == {"count": 450}


@pytest.mark.asyncio
async def test_paging_with_after_returns_every_relationship_once() -> None:
    first, sent = await _call("list_opencti_relationships", {"filters": json.dumps(_FILTERS), "limit": 2})
    assert "after='c2'" in str(first.content)
    assert "after" not in sent[0]["variables"]
    second, sent2 = await _call(
        "list_opencti_relationships", {"filters": json.dumps(_FILTERS), "limit": 2, "after": "c2"}
    )
    assert sent2[0]["variables"]["after"] == "c2"
    assert "Next page" not in str(second.content)
    ids = [r["id"] for r in first.structured + second.structured]
    assert ids == ["rel-1", "rel-2", "rel-3"]
    record = first.structured[0]
    assert record == {
        "id": "rel-1",
        "relationship_type": "uses",
        "from_id": "from-1",
        "from_type": "Intrusion-Set",
        "to_id": "to-1",
        "to_type": "Malware",
        "start_time": "2026-01-01T00:00:00Z",
        "stop_time": None,
        "confidence": 75,
        "created_at": "2026-02-01T00:00:00Z",
        "creator": "Analyst",
    }


@pytest.mark.asyncio
async def test_an_entity_call_sends_the_same_variables_as_before() -> None:
    _, sent = await _call(
        "list_opencti_relationships",
        {"entity_id": "ent-1", "relationship_type": "uses", "from_types": ["Malware"], "to_types": ["Sector"]},
    )
    assert sent[0]["variables"] == {
        "fromOrToId": ["ent-1"],
        "first": 20,
        "orderBy": "created_at",
        "orderMode": "desc",
        "relationship_type": ["uses"],
        "fromTypes": ["Malware"],
        "toTypes": ["Sector"],
    }


@pytest.mark.asyncio
async def test_an_invalid_order_by_is_refused_before_the_call() -> None:
    result, sent = await _call("list_opencti_relationships", {"order_by": "colour"})
    assert sent == []
    assert "StixCoreRelationshipsOrdering" in str(result.content)
    assert "start_time" in str(result.content)


@pytest.mark.asyncio
async def test_an_alias_is_sent_as_the_enum_key() -> None:
    _, sent = await _call("list_opencti_relationships", {"order_by": "start", "order_mode": "asc"})
    assert sent[0]["variables"]["orderBy"] == "start_time"
    assert sent[0]["variables"]["orderMode"] == "asc"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "types", [["stix-core-relationship"], ["stix-sighting-relationship"], ["uses"], ["Malware", "attributed-to"]]
)
async def test_list_entities_refuses_a_relationship_type_and_names_the_relationship_tool(types: list[str]) -> None:
    result, sent = await _call("list_opencti_entities", {"types": types})
    assert sent == []
    assert "list_opencti_relationships" in str(result.content)
    assert "domain object" in str(result.content)
