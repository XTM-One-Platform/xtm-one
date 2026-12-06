"""A flow run writes into ONE draft across its steps.

Each Integration node builds its tools anew, so without a run scope every write
of a run opened a draft of its own. The walker keeps the scope the provider
mirrors its write context into, and a context that is lost fails the step: no
other one is opened in its place without being asked.
"""

import uuid
from types import SimpleNamespace

import pytest

import app.integrations.providers.opencti.knowledge as knowledge_mod
from app.integrations.base import RUN_CONTEXT_LOST
from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti._common import _drop_dead_draft
from app.integrations.providers.opencti.draft_scope import DRAFT_HEADER
from app.services.flow_runner import FlowWalker, flow_integration_context
from app.tools.base import CallableToolExecutor, ToolDefinition

TOKEN = "https://demo.opencti.io||test-token"


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    def __init__(self, integration):
        self._integration = integration

    async def execute(self, _stmt):
        return _Result(self._integration)


class _OpenCti:
    """Just enough of OpenCTI: drafts are created, patches land in the sent one."""

    def __init__(self):
        self.drafts: list[str] = []
        self.dead: set[str] = set()
        self.writes: list[str | None] = []

    async def graphql(self, client, base_url, headers, query, variables=None, **_kw):
        draft = headers.get(DRAFT_HEADER)
        if "draftWorkspaceAdd" in query:
            self.drafts.append(f"draft-{len(self.drafts) + 1}")
            return {"draftWorkspaceAdd": {"id": self.drafts[-1]}}, None
        if draft in self.dead:
            return None, _drop_dead_draft(headers, draft, [{"message": "Could not find draft workspace"}])
        if "fieldPatch" in query:
            if not draft:
                return None, "Error: not sent - no draft."
            self.writes.append(draft)
            return {"stixCoreRelationshipEdit": {"fieldPatch": {"id": "rel-1", "updated_at": "now"}}}, None
        return {}, None


@pytest.fixture
def octi(monkeypatch):
    fake = _OpenCti()
    monkeypatch.setattr(knowledge_mod, "_graphql", fake.graphql)

    async def _build(db, bindings, context=None):
        executor = CallableToolExecutor()
        build_tools(
            TOKEN,
            executor,
            autonomous=context["autonomous"],
            scope_headers=context.get("scope_headers"),
        )
        names = ("update_opencti_relationship_field", "create_opencti_draft")
        return [ToolDefinition(name=n, description=n, input_schema={"type": "object"}) for n in names], executor

    monkeypatch.setattr("app.services.integration_tools.build_integration_tools", _build)
    return fake


def _walker(state=None):
    walker = object.__new__(FlowWalker)
    walker.db = _Db(SimpleNamespace(id=uuid.uuid4(), provider="opencti"))
    walker.user = SimpleNamespace(id=uuid.uuid4())
    walker._renderer = None
    walker.state = state if state is not None else {}
    return walker


async def _write(walker):
    return await walker._exec_integration(
        {
            "integration_id": str(walker.db._integration.id),
            "operation": "update_opencti_relationship_field",
            "parameters": {"relationship_id": "rel-1", "key": "start_time", "value": "2020-03-01T00:00:00.000Z"},
        }
    )


async def _new_draft(walker):
    return await walker._exec_integration(
        {"integration_id": str(walker.db._integration.id), "operation": "create_opencti_draft"}
    )


async def test_the_writes_of_a_run_share_the_draft_the_first_one_opened(octi):
    walker = _walker()
    for _ in range(3):
        assert (await _write(walker)).error is None
    assert octi.drafts == ["draft-1"]
    assert octi.writes == ["draft-1"] * 3
    assert walker.state["run_scope"] == {DRAFT_HEADER: "draft-1"}


async def test_a_draft_created_by_a_step_receives_the_later_writes(octi):
    walker = _walker()
    for _ in range(2):  # two passes of a loop that opens its own draft
        assert (await _new_draft(walker)).error is None
        await _write(walker)
        await _write(walker)
    assert octi.writes == ["draft-1", "draft-1", "draft-2", "draft-2"]


async def test_a_resumed_run_and_a_sub_flow_start_in_the_same_draft(octi):
    parent = _walker()
    await _new_draft(parent)
    child = _walker({"run_scope": dict(parent.state["run_scope"])})
    assert (await _write(child)).error is None
    assert octi.drafts == ["draft-1"]
    assert octi.writes == ["draft-1"]


async def test_a_lost_draft_fails_the_step_and_none_replaces_it(octi):
    walker = _walker()
    await _write(walker)
    octi.dead.add("draft-1")

    lost = await _write(walker)
    assert lost.error and "draft-1" in lost.error
    assert walker.state["run_scope"] == {RUN_CONTEXT_LOST: "draft-1"}

    again = await _write(walker)
    assert again.error and "draft-1" in again.error
    assert octi.drafts == ["draft-1"]
    assert octi.writes == ["draft-1"]


async def test_choosing_a_new_draft_ends_the_refusal(octi):
    walker = _walker()
    await _write(walker)
    octi.dead.add("draft-1")
    await _write(walker)

    assert (await _new_draft(walker)).error is None
    assert (await _write(walker)).error is None
    assert walker.state["run_scope"] == {DRAFT_HEADER: "draft-2"}


def test_the_flow_context_carries_the_run_scope_itself():
    scope: dict[str, str] = {}
    assert flow_integration_context("u", scope)["scope_headers"] is scope
    assert "scope_headers" not in flow_integration_context("u")


def test_a_walker_starts_in_the_scope_its_caller_handed_over():
    run = SimpleNamespace(state=None, graph={}, trigger_context={"run_scope": {DRAFT_HEADER: "draft-9"}})
    walker = FlowWalker(None, run, SimpleNamespace(id=uuid.uuid4()))
    assert walker.state["run_scope"] == {DRAFT_HEADER: "draft-9"}
    resumed = SimpleNamespace(
        state={"run_scope": {DRAFT_HEADER: "draft-10"}}, graph={}, trigger_context=run.trigger_context
    )
    assert FlowWalker(None, resumed, walker.user).state["run_scope"] == {DRAFT_HEADER: "draft-10"}
