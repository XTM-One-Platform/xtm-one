"""#3480: the OpenCTI create tools resolve ``object_marking`` before writing.

OpenCTI drops a marking definition name such as ``TLP:CLEAR`` in
``objectMarking`` with no error, so a container created with it answered
"Container created" and was stored unmarked. Every create tool now resolves
each ref (internal id, STIX id or definition name) with
``markings.resolve_markings`` and writes the internal ids; an unknown ref is
refused with no mutation sent. Pinned against a stubbed ``_graphql``.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

import app.integrations.providers.opencti.knowledge as knowledge_mod
from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti import markings as markings_mod
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencti.io||test-token"

TLP_CLEAR = {
    "id": "11111111-1111-4111-8111-111111111111",
    "standard_id": "marking-definition--94868c89-4ee5-4a9a-a3ee-c2a7d5b9fbaf",
    "x_opencti_stix_ids": [],
    "definition": "TLP:CLEAR",
    "definition_type": "TLP",
    "x_opencti_order": 1,
}

#: (tool, arguments without markings, the stub key holding what was written)
CREATE_TOOLS: list[tuple[str, dict[str, Any]]] = [
    ("create_opencti_container", {"container_type": "Grouping", "name": "Package", "context": "detection"}),
    ("create_opencti_entity", {"type": "Malware", "name": "Emotet"}),
    ("create_opencti_indicator", {"name": "i", "pattern": "[ipv4-addr:value = '1.2.3.4']"}),
    ("create_opencti_observable", {"type": "IPv4-Addr", "value": "1.2.3.4"}),
    ("create_opencti_note", {"content": "seen", "object_ids": ["a"]}),
    ("create_opencti_relationship", {"from_id": "a", "to_id": "b", "relationship_type": "uses"}),
    (
        "create_opencti_indicators_from_collected",
        {"items": [{"name": "r", "pattern": "title: r"}], "pattern_type": "sigma", "link_sources": False},
    ),
]


class _Stub:
    """An OpenCTI holding TLP:CLEAR; keeps the variables of every mutation sent."""

    def __init__(self) -> None:
        self.mutations: list[dict[str, Any]] = []

    async def __call__(
        self,
        _client: Any,
        _base_url: str,
        _headers: Any,
        query: str,
        variables: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": TLP_CLEAR}]}}, None
        if "markingDefinition(id" in query:
            hit = variables.get("id") in (TLP_CLEAR["id"], TLP_CLEAR["standard_id"])
            return {"markingDefinition": TLP_CLEAR if hit else None}, None
        if query.lstrip().startswith("mutation"):
            self.mutations.append(variables)
            if "indicatorAdd" in query:
                return {"indicatorAdd": {"id": "ind-1", "name": "i"}}, None
            return {}, None
        return {}, None


def _build(monkeypatch: pytest.MonkeyPatch, stub: _Stub) -> CallableToolExecutor:
    @contextlib.asynccontextmanager
    async def _client(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(knowledge_mod, "_client", _client)
    monkeypatch.setattr(knowledge_mod, "_graphql", stub)
    executor = CallableToolExecutor()
    # direct_mutations skips the draft gate: the mutation input is what is pinned.
    build_tools(TOKEN, executor, direct_mutations=True)
    return executor


def _written_markings(variables: dict[str, Any]) -> Any:
    """``objectMarking`` as sent: in ``input`` for an AddInput, top-level for an observable."""
    return (variables.get("input") or {}).get("objectMarking", variables.get("objectMarking"))


@pytest.mark.parametrize(("tool", "arguments"), CREATE_TOOLS, ids=[t for t, _ in CREATE_TOOLS])
@pytest.mark.parametrize(
    "ref", ["TLP:CLEAR", "tlp:clear", TLP_CLEAR["standard_id"], TLP_CLEAR["id"]], ids=["name", "lower", "stix", "id"]
)
async def test_every_create_tool_writes_the_internal_id(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], ref: str
) -> None:
    stub = _Stub()
    executor = _build(monkeypatch, stub)
    result = await executor.execute_tool(
        ToolCall(id="call-1", name=tool, arguments={**arguments, "object_marking": [ref]})
    )
    assert stub.mutations, result.content
    assert _written_markings(stub.mutations[0]) == [TLP_CLEAR["id"]], result.content
    assert "TLP:CLEAR" in result.content


@pytest.mark.parametrize(("tool", "arguments"), CREATE_TOOLS, ids=[t for t, _ in CREATE_TOOLS])
async def test_an_unknown_marking_is_refused_with_no_mutation(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    stub = _Stub()
    executor = _build(monkeypatch, stub)
    result = await executor.execute_tool(
        ToolCall(id="call-1", name=tool, arguments={**arguments, "object_marking": ["TLP:CLEAR", "TLP:NOPE"]})
    )
    assert "'TLP:NOPE'" in result.content
    assert "Nothing was written" in result.content
    assert stub.mutations == []


async def test_no_marking_writes_no_object_marking(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _Stub()
    executor = _build(monkeypatch, stub)
    await executor.execute_tool(
        ToolCall(id="call-1", name="create_opencti_entity", arguments={"type": "Malware", "name": "Emotet"})
    )
    assert _written_markings(stub.mutations[0]) is None


def _page_gql(
    catalog: list[dict[str, Any]], searched: list[dict[str, Any]], calls: list[dict[str, Any] | None]
) -> markings_mod.Gql:
    async def gql(query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        calls.append(variables)
        nodes = searched if (variables or {}).get("search") else catalog
        return {"markingDefinitions": {"edges": [{"node": n} for n in nodes]}}, None

    return gql


async def test_a_name_past_a_full_catalog_page_is_searched() -> None:
    """Review on #3481: a full first page does not make a later name unknown."""
    page = [{**TLP_CLEAR, "id": f"id-{i}", "definition": f"STATEMENT:{i}"} for i in range(markings_mod._CATALOG_SIZE)]
    calls: list[dict[str, Any] | None] = []
    resolved, err = await markings_mod.resolve_markings(_page_gql(page, [TLP_CLEAR], calls), ["tlp:clear"])
    assert err is None
    assert [n["id"] for n in resolved] == [TLP_CLEAR["id"]]
    assert calls[-1] == {"first": markings_mod._CATALOG_SIZE, "search": "tlp:clear"}


async def test_a_short_catalog_page_does_not_search_again() -> None:
    calls: list[dict[str, Any] | None] = []
    resolved, err = await markings_mod.resolve_markings(_page_gql([], [TLP_CLEAR], calls), ["TLP:NOPE"])
    assert resolved == []
    assert err is not None and "'TLP:NOPE'" in err
    assert len(calls) == 1
