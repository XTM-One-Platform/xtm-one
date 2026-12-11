"""A raise of an ordered marking replaces the lower one (xtm-one #4958).

``add_opencti_marking`` sent one ``relationAdd`` and never read what the object
held: raising a Grouping from TLP:CLEAR to TLP:AMBER+STRICT left both. An
ordered type (TLP, PAP) now holds one level: a raise removes the lower marking
and names it, an add at or below the level held is refused with nothing
changed, and a statement is still added next to the others. The mass operation
pairs an ordered ADD with the REMOVE of the lower markings of its type.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import app.integrations.providers.opencti.knowledge as knowledge_mod
from app.integrations.providers.opencti import background_tasks, build_tools
from app.integrations.providers.opencti._common import _operation_names
from app.integrations.providers.opencti.markings import ordered_raise
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.opencti.io||test-token"
DRAFT = "draft-1"


def _marking(n: int, name: str, kind: str, order: int) -> dict[str, Any]:
    return {
        "id": f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-00000000000{n}",
        "standard_id": f"marking-definition--{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-00000000000{n}",
        "x_opencti_stix_ids": [],
        "definition": name,
        "definition_type": kind,
        "x_opencti_order": order,
    }


TLP_CLEAR = _marking(1, "TLP:CLEAR", "TLP", 1)
TLP_GREEN = _marking(2, "TLP:GREEN", "TLP", 2)
TLP_AMBER = _marking(3, "TLP:AMBER", "TLP", 3)
TLP_AMBER_STRICT = _marking(4, "TLP:AMBER+STRICT", "TLP", 4)
STATEMENT = _marking(5, "Copyright Filigran", "statement", 0)
PAP_GREEN = _marking(6, "PAP:GREEN", "PAP", 2)
CATALOG = [TLP_CLEAR, TLP_GREEN, TLP_AMBER, TLP_AMBER_STRICT, STATEMENT, PAP_GREEN]
_PARENTS = ["Basic-Object", "Stix-Object", "Stix-Core-Object", "Stix-Domain-Object", "Container"]


class _OpenCTI:
    """``_graphql`` stand-in for one Grouping whose markings the mutations change."""

    def __init__(self, held: list[dict[str, Any]]):
        self.held = list(held)
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        self.calls.append((query, variables))
        variables = variables or {}
        label, _root = _operation_names(query)
        if label == "RefTarget":
            return {
                "stixObjectOrStixRelationship": {
                    "id": "grouping-1",
                    "entity_type": "Grouping",
                    "parent_types": _PARENTS,
                    "objectMarking": [dict(m) for m in self.held],
                }
            }, None
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": m} for m in CATALOG]}}, None
        if "markingDefinition(id" in query:
            hit = next((m for m in CATALOG if m["id"] == variables.get("id")), None)
            return {"markingDefinition": hit}, None
        if label == "AddMarking":
            to_id = variables["input"]["toId"]
            self.held.append(next(m for m in CATALOG if m["id"] == to_id))
            return {}, None
        if label == "RemoveMarking":
            self.held = [m for m in self.held if m["id"] != variables["toId"]]
            return {}, None
        return {}, None

    def mutations(self) -> list[tuple[str, dict[str, Any]]]:
        return [(_operation_names(q)[0], v or {}) for q, v in self.calls if q.lstrip().startswith("mutation")]


def _executor(monkeypatch: pytest.MonkeyPatch, stub: _OpenCTI) -> CallableToolExecutor:
    monkeypatch.setattr(knowledge_mod, "_graphql", stub)
    monkeypatch.setattr("app.integrations.providers.opencti.markings._graphql", stub, raising=False)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers={"opencti-draft-id": DRAFT})
    return executor


async def _add(executor: CallableToolExecutor, marking: str) -> Any:
    return await executor.execute_tool(
        ToolCall(
            id="c",
            name="add_opencti_marking",
            arguments={"entity_id": "grouping-1", "marking_definition_id": marking},
        )
    )


def _tlps(stub: _OpenCTI) -> list[str]:
    return [m["definition"] for m in stub.held if m["definition_type"] == "TLP"]


async def test_a_raise_replaces_the_lower_tlp_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([TLP_CLEAR])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "TLP:AMBER+STRICT")

    assert not result.is_error, result.content
    assert _tlps(stub) == ["TLP:AMBER+STRICT"]
    assert "It replaced TLP:CLEAR." in result.content
    assert [name for name, _v in stub.mutations()] == ["AddMarking", "RemoveMarking"]
    assert stub.mutations()[1][1]["toId"] == TLP_CLEAR["id"]


async def test_a_raise_by_internal_id_replaces_too(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([TLP_CLEAR, STATEMENT])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, TLP_AMBER["id"])

    assert not result.is_error, result.content
    assert _tlps(stub) == ["TLP:AMBER"]
    assert "Copyright Filigran" in [m["definition"] for m in stub.held]
    assert "It replaced TLP:CLEAR." in result.content


async def test_a_lower_tlp_on_a_stricter_object_is_refused_nothing_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([TLP_AMBER])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "TLP:GREEN")

    assert result.is_error
    assert "TLP:AMBER" in result.content and "Nothing was changed" in result.content
    assert "grouping-1" not in result.content
    assert stub.mutations() == []
    assert _tlps(stub) == ["TLP:AMBER"]


async def test_the_marking_already_held_is_added_again_without_a_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([TLP_AMBER])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "TLP:AMBER")

    # The marking held is the one added: nothing blocks, nothing is removed.
    assert not result.is_error, result.content
    assert [name for name, _v in stub.mutations()] == ["AddMarking"]


async def test_a_statement_next_to_a_tlp_keeps_both(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([TLP_AMBER])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "Copyright Filigran")

    assert not result.is_error, result.content
    assert sorted(m["definition"] for m in stub.held) == ["Copyright Filigran", "TLP:AMBER"]
    assert [name for name, _v in stub.mutations()] == ["AddMarking"]
    assert "replaced" not in result.content


async def test_another_ordered_type_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _OpenCTI([PAP_GREEN, TLP_CLEAR])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "TLP:GREEN")

    assert not result.is_error, result.content
    assert sorted(m["definition"] for m in stub.held) == ["PAP:GREEN", "TLP:GREEN"]


async def test_a_replace_opencti_already_made_is_confirmed_on_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ServerReplaces(_OpenCTI):
        async def __call__(
            self,
            client: Any,
            base_url: str,
            headers: Any,
            query: str,
            variables: dict[str, Any] | None = None,
            **kw: Any,
        ) -> tuple[dict[str, Any], str | None]:
            label, _root = _operation_names(query)
            if label == "AddMarking":
                self.calls.append((query, variables))
                to_id = (variables or {})["input"]["toId"]
                self.held = [m for m in self.held if m["definition_type"] != "TLP"]
                self.held.append(next(m for m in CATALOG if m["id"] == to_id))
                return {}, None
            if label == "RemoveMarking":
                self.calls.append((query, variables))
                return {}, "GraphQL error in 'RemoveMarking': relation not found"
            return await super().__call__(client, base_url, headers, query, variables, **kw)

    stub = _ServerReplaces([TLP_CLEAR])
    executor = _executor(monkeypatch, stub)

    result = await _add(executor, "TLP:AMBER")

    assert not result.is_error, result.content
    assert _tlps(stub) == ["TLP:AMBER"]
    assert "It replaced TLP:CLEAR." in result.content
    assert "Warning" not in result.content


def test_ordered_raise() -> None:
    assert ordered_raise([TLP_CLEAR, STATEMENT, PAP_GREEN], TLP_AMBER) == ([TLP_CLEAR], [])
    assert ordered_raise([TLP_AMBER_STRICT], TLP_GREEN) == ([], [TLP_AMBER_STRICT])
    assert ordered_raise([TLP_CLEAR], STATEMENT) == ([], [])
    assert ordered_raise([TLP_AMBER], TLP_AMBER) == ([], [])


# ── The mass operation ────────────────────────────────────────────────


class _Tasks:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        self.calls.append((query, variables))
        if "markingDefinitions(" in query or "MarkingDefinitions" in query:
            return {"markingDefinitions": {"edges": [{"node": m} for m in CATALOG]}}, None
        if "listTaskAdd" in query:
            return {"listTaskAdd": {"id": "task-1", "type": "LIST", "task_expected_number": 2}}, None
        return {}, None

    def task_actions(self) -> list[dict[str, Any]]:
        [variables] = [v for q, v in self.calls if "TaskAdd" in q and v is not None]
        actions: list[dict[str, Any]] = variables["input"]["actions"]
        return actions


def _task_executor(monkeypatch: pytest.MonkeyPatch, fake: _Tasks, **kwargs: Any) -> CallableToolExecutor:
    monkeypatch.setattr(background_tasks, "_graphql", fake)

    async def _catalog(gql: Any, search: str = "", limit: int = 500) -> tuple[list[dict[str, Any]], str | None]:
        data, err = await gql("query MarkingDefinitions", None)
        return [e["node"] for e in (data.get("markingDefinitions") or {}).get("edges") or []], err

    monkeypatch.setattr("app.integrations.providers.opencti.markings.fetch_markings", _catalog)
    monkeypatch.setattr(background_tasks, "fetch_markings", _catalog)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, direct_mutations=True, **kwargs)
    return executor


async def _task(executor: CallableToolExecutor, values: list[str]) -> str:
    result = await executor.execute_tool(
        ToolCall(
            id="t",
            name=background_tasks.TOOL_NAME,
            arguments={"ids": ["a", "b"], "actions": [{"type": "ADD", "field": "marking", "values": values}]},
        )
    )
    return result.content


async def test_a_bulk_raise_removes_the_lower_levels_without_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Tasks()
    executor = _task_executor(monkeypatch, fake, autonomous=True)

    out = await _task(executor, ["TLP:AMBER"])

    assert "Background task created" in out, out
    actions = fake.task_actions()
    assert actions[0] == {
        "type": "ADD",
        "context": {"field": "object-marking", "type": "RELATION", "values": [TLP_AMBER["id"]]},
    }
    assert actions[1]["type"] == "REMOVE"
    assert sorted(actions[1]["context"]["values"]) == sorted([TLP_CLEAR["id"], TLP_GREEN["id"]])
    assert len(actions) == 2


async def test_a_bulk_statement_adds_only(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Tasks()
    executor = _task_executor(monkeypatch, fake)

    await _task(executor, ["Copyright Filigran"])

    assert [a["type"] for a in fake.task_actions()] == ["ADD"]


async def test_an_explicit_bulk_marking_removal_still_needs_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Tasks()
    executor = _task_executor(monkeypatch, fake, autonomous=True)

    result = await executor.execute_tool(
        ToolCall(
            id="t",
            name=background_tasks.TOOL_NAME,
            arguments={"ids": ["a"], "actions": [{"type": "REMOVE", "field": "marking", "values": ["TLP:AMBER"]}]},
        )
    )

    assert "Refused" in result.content
    assert not [q for q, _v in fake.calls if "TaskAdd" in q]


def test_the_bulk_raise_plan_is_readable() -> None:
    plan = json.dumps({"type": "REMOVE", "context": {"field": "object-marking"}})
    assert background_tasks.is_destructive(json.loads(plan))
