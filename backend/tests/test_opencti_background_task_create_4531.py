"""create_opencti_background_task (xtm-one #4531): one OpenCTI background task for
a bulk change, QUERY on a FilterGroup or LIST on ids, values resolved before any
write, destructive actions behind the approval path, draft-gated."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.integrations.providers.opencti import background_tasks, build_tools
from app.integrations.providers.opencti._common import _DRAFT_REQUIRED_TOOLS
from app.integrations.providers.opencti.capabilities import TOOL_CAPABILITIES
from app.tools.base import (HITL_APPROVAL_KEYWORD, CallableToolExecutor,
                            ToolCall)

TOKEN = "https://demo.opencti.io||test-token"
TOOL = background_tasks.TOOL_NAME
NOTE_FILTER = json.dumps({"mode": "and", "filters": [{"key": "entity_type", "values": ["Note"]}], "filterGroups": []})
TLP_AMBER = {"id": "11111111-1111-4111-8111-111111111111", "definition": "TLP:AMBER", "definition_type": "TLP"}


class _FakeGraphQL:
    """Answers by query marker and records every call."""

    def __init__(self, answers: dict[str, tuple[dict[str, Any], str | None]] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        self.calls.append((query, variables))
        for marker, answer in self.answers.items():
            if marker in query:
                return answer
        return {}, None

    def mutations(self) -> list[dict[str, Any]]:
        return [v for q, v in self.calls if "TaskAdd" in q and v is not None]


def _task(root: str, expected: int = 3, kind: str = "QUERY") -> tuple[dict[str, Any], None]:
    return {root: {"id": "task-1", "type": kind, "task_expected_number": expected, "completed": False}}, None


def _markings_answer() -> tuple[dict[str, Any], None]:
    return {"markingDefinitions": {"edges": [{"node": TLP_AMBER}]}}, None


def _executor(monkeypatch: pytest.MonkeyPatch, fake: _FakeGraphQL, **kwargs: Any) -> CallableToolExecutor:
    monkeypatch.setattr(background_tasks, "_graphql", fake)

    async def _no_markings_page(gql: Any, search: str = "") -> tuple[list[dict[str, Any]], str | None]:
        data, err = await gql("query MarkingDefinitions", None)
        return [e["node"] for e in (data.get("markingDefinitions") or {}).get("edges") or []], err

    monkeypatch.setattr("app.integrations.providers.opencti.markings.fetch_markings", _no_markings_page)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, direct_mutations=True, **kwargs)
    return executor


async def _call(executor: CallableToolExecutor, **arguments: Any) -> str:
    result = await executor.execute_tool(ToolCall(id="c", name=TOOL, arguments=arguments))
    return result.content


def test_registered_draft_gated_and_capability_gated() -> None:
    executor = CallableToolExecutor()
    defs = {t.name: t for t in build_tools(TOKEN, executor)}
    assert TOOL in defs and TOOL in executor._handlers
    assert TOOL in _DRAFT_REQUIRED_TOOLS
    assert TOOL_CAPABILITIES[TOOL] == (("KNOWLEDGE_KNUPDATE",),)
    schema = defs[TOOL].input_schema
    assert schema["required"] == ["actions"]
    assert schema["properties"]["actions"]["items"]["properties"]["type"]["enum"] == list(background_tasks.ACTION_TYPES)
    assert len(json.dumps(schema)) < 2500


@pytest.mark.asyncio
async def test_query_task_adds_a_marking_resolved_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGraphQL({"MarkingDefinitions": _markings_answer(), "queryTaskAdd": _task("queryTaskAdd", 1500)})
    executor = _executor(monkeypatch, fake)
    out = await _call(
        executor, filters=NOTE_FILTER, actions=[{"type": "ADD", "field": "marking", "values": ["TLP:AMBER"]}]
    )
    assert "Background task created" in out and "task-1" in out and "1500 object(s)" in out
    [variables] = fake.mutations()
    task_input = variables["input"]
    assert task_input["scope"] == "KNOWLEDGE"
    assert json.loads(task_input["filters"])["filters"][0]["values"] == ["Note"]
    assert task_input["actions"] == [
        {"type": "ADD", "context": {"field": "object-marking", "type": "RELATION", "values": [TLP_AMBER["id"]]}}
    ]
    assert "ids" not in task_input


@pytest.mark.asyncio
async def test_list_task_replaces_a_label_and_sets_an_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    label = {"id": "22222222-2222-4222-8222-222222222222", "value": "phishing", "color": "#ff0000"}
    fake = _FakeGraphQL({"LabelByName": ({"label": label}, None), "listTaskAdd": _task("listTaskAdd", 2, "LIST")})
    executor = _executor(monkeypatch, fake)
    out = await _call(
        executor,
        ids=["a", "b"],
        actions=[
            {"type": "REPLACE", "field": "objectLabel", "values": ["Phishing"]},
            {"type": "REPLACE", "field": "confidence", "values": ["80"]},
        ],
    )
    assert "LIST (id: task-1)" in out
    [variables] = fake.mutations()
    assert variables["input"]["ids"] == ["a", "b"]
    assert variables["input"]["actions"] == [
        {"type": "REPLACE", "context": {"field": "object-label", "type": "RELATION", "values": [label["id"]]}},
        {"type": "REPLACE", "context": {"field": "confidence", "type": "ATTRIBUTE", "values": ["80"]}},
    ]


@pytest.mark.asyncio
async def test_an_unknown_marking_or_label_creates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGraphQL({"MarkingDefinitions": _markings_answer(), "FindLabel": ({"labels": {"edges": []}}, None)})
    executor = _executor(monkeypatch, fake)
    out = await _call(
        executor, filters=NOTE_FILTER, actions=[{"type": "ADD", "field": "marking", "values": ["PAP:RED"]}]
    )
    assert "no marking definition matches 'PAP:RED'" in out and "Nothing was created" in out
    out = await _call(executor, filters=NOTE_FILTER, actions=[{"type": "ADD", "field": "label", "values": ["nope"]}])
    assert "no label matches 'nope'" in out
    assert fake.mutations() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"actions": [{"type": "ADD", "field": "label", "values": ["x"]}]},
        {"actions": [{"type": "ADD", "field": "label", "values": ["x"]}], "ids": ["a"], "filters": NOTE_FILTER},
        {"actions": [{"type": "ADD", "field": "label", "values": ["x"]}], "filters": '{"mode": "and", "filters": []}'},
        {"actions": [{"type": "MERGE"}], "ids": ["a"]},
        {"actions": [], "ids": ["a"]},
    ],
)
async def test_malformed_requests_create_nothing(monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> None:
    fake = _FakeGraphQL()
    executor = _executor(monkeypatch, fake)
    out = await _call(executor, **arguments)
    assert out.startswith("Error") and "Nothing was created" in out
    assert fake.mutations() == []


@pytest.mark.asyncio
async def test_delete_needs_confirmation_in_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGraphQL({"stixCoreObjectsNumber": ({"stixCoreObjectsNumber": {"count": 42}}, None)})
    fake.answers["queryTaskAdd"] = _task("queryTaskAdd", 42)
    executor = _executor(monkeypatch, fake)
    out = await _call(executor, filters=NOTE_FILTER, actions=[{"type": "DELETE"}])
    assert "Approval required" in out and "42 STIX core object(s)" in out
    assert fake.mutations() == []
    out = await _call(executor, filters=NOTE_FILTER, actions=[{"type": "DELETE"}], confirm=True)
    assert "Background task created" in out
    assert fake.mutations()[0]["input"]["actions"] == [{"type": "DELETE"}]


@pytest.mark.asyncio
async def test_autonomous_delete_is_refused_without_hitl(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGraphQL()
    executor = _executor(monkeypatch, fake, autonomous=True)
    out = await _call(executor, ids=["a"], actions=[{"type": "DELETE"}], confirm=True)
    assert out.startswith("❌ Refused") and fake.mutations() == []


@pytest.mark.asyncio
async def test_autonomous_marking_removal_runs_on_the_approval_of_this_task(monkeypatch: pytest.MonkeyPatch) -> None:
    approved: set[str] = set()
    asked: list[str] = []

    async def approval(code: str) -> bool:
        asked.append(code)
        return code in approved

    fake = _FakeGraphQL({"MarkingDefinitions": _markings_answer(), "listTaskAdd": _task("listTaskAdd", 1, "LIST")})
    executor = _executor(monkeypatch, fake, autonomous=True, hitl_approval_fn=approval)
    arguments = {"ids": ["a"], "actions": [{"type": "REMOVE", "field": "marking", "values": ["TLP:AMBER"]}]}
    out = await _call(executor, **arguments)
    code = asked[-1]
    assert f"{HITL_APPROVAL_KEYWORD} {code}" in out and fake.mutations() == []
    approved.add(code)
    out = await _call(executor, **arguments)
    assert "Background task created" in out and len(fake.mutations()) == 1
    # Another target is another task: the approval does not carry over.
    other = await _call(executor, ids=["b"], actions=arguments["actions"])
    assert "Approval required" in other and len(fake.mutations()) == 1


def test_action_code_binds_target_and_actions() -> None:
    actions = [{"type": "DELETE"}]
    code = background_tasks.action_code({"ids": ["a"]}, actions)
    assert code.startswith("T-") and len(code) == 10
    assert code == background_tasks.action_code({"ids": ["a"]}, [{"type": "DELETE"}])
    assert code != background_tasks.action_code({"ids": ["b"]}, actions)
    assert background_tasks.is_destructive({"type": "DELETE"})
    assert background_tasks.is_destructive({"type": "REPLACE", "context": {"field": "object-marking"}})
    assert not background_tasks.is_destructive({"type": "REMOVE", "context": {"field": "object-label"}})


@pytest.mark.asyncio
async def test_the_draft_gate_wraps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGraphQL()
    monkeypatch.setattr(background_tasks, "_graphql", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    assert getattr(executor._handlers[TOOL], "__wrapped__", None) is not None
    out = await _call(executor, ids=["a"], actions=[{"type": "ADD", "field": "label", "values": ["x"]}])
    assert "draft" in out.lower() and fake.mutations() == []
