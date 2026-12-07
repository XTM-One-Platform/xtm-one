"""An evaluation's run is served by the models it names, at every hop it makes.

An evaluation's flow subject runs as a manual flow run, in a worker. Its LLM
nodes and its agent nodes resolved their models with the failover chain: a
model its provider refused was answered by another provider's, and the flow's
answer was scored as if the named model had given it. The evaluation now
creates the run inside ``pinned_models``: a resolution in the scope gets the
named model alone, and the work the run starts in another worker (a flow it
calls, a task an agent delegates, an assignment it waits on) carries the pin
there. An event the run raises starts work that is no part of it: unpinned.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.llm import router
from app.llm.provider_access import (
    MODELS_PINNED_KEY,
    models_pinned,
    pinned_models,
    queued_models_pinned,
    with_models_pin,
)
from app.services.event_bus import EventBus

# ── resolution ───────────────────────────────────────────────────────────────


class _Result:
    def __init__(self, configs):
        self._configs = configs

    def scalars(self):
        return self

    def all(self):
        return self._configs


class _ConfigsSession:
    """The one query the router makes here: the provider configs."""

    def __init__(self, configs):
        self._results = [_Result(configs)]

    async def execute(self, _statement):
        if not self._results:
            raise AssertionError("Unexpected extra execute() call")
        return self._results.pop(0)


def _chat(provider: str, model: str):
    return SimpleNamespace(
        id=uuid.uuid4(), provider=provider, available_models=[model], default_model=None, api_key_enc="enc"
    )


def _providers(monkeypatch):
    """Two providers serving one chat model each: the first is the named model's."""

    async def _settings(_db):
        return SimpleNamespace(agent_default_model=None, agent_default_provider_id=None, fallback_model=None)

    def _instance(config):
        return SimpleNamespace(
            provider_name=config.provider,
            max_tools=0,
            context_window=0,
            context_windows={},
            max_output_tokens=0,
            max_output_tokens_overrides={},
        )

    monkeypatch.setattr("app.api.v1.platform_settings_helpers.get_platform_settings", _settings)
    monkeypatch.setattr(router, "_get_cached_provider", _instance)
    return [_chat("openai", "gpt-5.1"), _chat("anthropic", "claude-sonnet-5-5")]


def test_a_resolution_inside_the_pin_gets_the_named_model_alone(monkeypatch):
    configs = _providers(monkeypatch)

    def _resolve():
        return asyncio.run(router.get_llm_for_user(_ConfigsSession(configs), None, model_override="gpt-5.1"))

    unpinned, _model = _resolve()
    with pinned_models():
        pinned, model = _resolve()

    # Outside: another provider answers when the named model fails.
    assert isinstance(unpinned, router.FailoverLLMProvider)
    # Inside: the named model alone, whatever the caller asked.
    assert not isinstance(pinned, router.FailoverLLMProvider)
    assert (pinned.provider_name, model) == ("openai", "gpt-5.1")
    assert models_pinned() is False


def test_a_flow_llm_node_inside_the_pin_resolves_its_model_alone(monkeypatch):
    """A condition, a tool selector or a workset pass: ``flow_llm.resolve_llm``."""
    from app.services.flow_llm import LlmSettings, resolve_llm

    configs = _providers(monkeypatch)
    settings = LlmSettings(model="claude-sonnet-5-5")

    def _resolve():
        return asyncio.run(resolve_llm(_ConfigsSession(configs), settings, user_id=None))

    unpinned, _model = _resolve()
    with pinned_models():
        pinned, model = _resolve()

    assert isinstance(unpinned, router.FailoverLLMProvider)
    assert not isinstance(pinned, router.FailoverLLMProvider)
    assert (pinned.provider_name, model) == ("anthropic", "claude-sonnet-5-5")


# ── the scope and what queued work records ──────────────────────────────────


def test_queued_work_records_the_pin_only_from_inside_the_scope():
    context = {"source": "evaluation"}
    assert with_models_pin(context) is context
    assert with_models_pin(None) is None
    with pinned_models():
        assert models_pinned() is True
        assert with_models_pin(context) == {"source": "evaluation", MODELS_PINNED_KEY: True}
        assert with_models_pin(None) == {MODELS_PINNED_KEY: True}
        with pinned_models(False):
            # A no-op: an inactive scope never lifts an open one.
            assert models_pinned() is True
    assert models_pinned() is False
    assert context == {"source": "evaluation"}


def test_only_a_recorded_true_reopens_the_pin():
    assert queued_models_pinned({MODELS_PINNED_KEY: True}) is True
    for record in ({}, None, {MODELS_PINNED_KEY: "true"}, {MODELS_PINNED_KEY: 1}, {MODELS_PINNED_KEY: False}, "x"):
        assert queued_models_pinned(record) is False


@pytest.mark.asyncio
async def test_in_process_hops_keep_the_pin():
    """A consult, a nested turn, a task the run spawns in process: its asyncio context, or a copy of it."""

    async def _hop():
        return models_pinned()

    with pinned_models():
        assert await _hop() is True
        assert await asyncio.create_task(_hop()) is True
    assert models_pinned() is False


async def _drain(bus: EventBus) -> None:
    while pending := [task for task in bus._background_tasks if not task.done()]:
        await asyncio.gather(*pending)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [False, True], ids=["background", "awaited"])
async def test_the_work_an_event_starts_is_no_part_of_the_run(wait):
    bus = EventBus()
    seen: list[bool] = []

    async def _listener(_event):
        seen.append(models_pinned())

    bus.add_listener("work_item.completed", _listener)
    with pinned_models():
        await bus.emit("work_item.completed", {"work_item_id": "x"}, wait=wait)
        # The emitter keeps its own scope.
        assert models_pinned() is True
    await _drain(bus)
    assert seen == [False]


# ── flow runs ───────────────────────────────────────────────────────────────


class _CaptureDB:
    def __init__(self):
        self.added: list = []

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, _stmt, _params=None):
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_a_flow_run_created_inside_the_pin_carries_it(monkeypatch):
    """The evaluation's own run, a flow its ``flow.call`` node or an agent's ``run_flow`` calls."""
    from app.services import flow_runner, orchestration_engine

    monkeypatch.setattr("app.services.assignment_pause.refuse_flow_if_owner_deactivated", AsyncMock())
    monkeypatch.setattr(orchestration_engine, "create_execution", AsyncMock())
    flow = SimpleNamespace(
        id=uuid.uuid4(),
        version_number=3,
        graph={},
        is_company_managed=False,
        shared_group_ids=None,
        shared_user_ids=None,
        access_restricted=False,
    )

    async def _create():
        return await flow_runner.create_flow_run(
            _CaptureDB(),
            flow,
            trigger_type="manual",
            trigger_payload={},
            trigger_context={"source": "evaluation"},
            user_id=None,
        )

    outside = await _create()
    with pinned_models():
        inside = await _create()

    assert outside.trigger_context == {"source": "evaluation"}
    assert inside.trigger_context == {"source": "evaluation", MODELS_PINNED_KEY: True}


def test_an_evaluation_creates_its_flow_run_inside_the_pin():
    from app.services.evaluation.flow_subject import run_flow_for_entry

    source = inspect.getsource(run_flow_for_entry)
    assert "with pinned_models():" in source
    # Both the run and its sandbox copy's are created in the scope.
    scope = source.split("with pinned_models():", 1)[1].split("except FlowOwnerDeactivatedError", 1)[0]
    assert "start_sandbox_flow_run(" in scope
    assert "create_flow_run(" in scope


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False], ids=["pinned", "other"])
async def test_the_flow_worker_reopens_the_pin(monkeypatch, recorded):
    from app.models.flow_run import FLOW_RUN_STATUS_PENDING
    from app.services import flow_runner
    from app.services.orchestration_adapters.base import AdapterContext
    from app.services.orchestration_adapters.flow import FlowAdapter

    run = SimpleNamespace(
        id=uuid.uuid4(),
        status=FLOW_RUN_STATUS_PENDING,
        user_id=uuid.uuid4(),
        trigger_context={"source": "evaluation", **({MODELS_PINNED_KEY: True} if recorded else {})},
        error=None,
    )
    user = SimpleNamespace(id=run.user_id)

    class _DB:
        def __init__(self):
            self._rows = [run, user]

        async def execute(self, _stmt, *_a, **_k):
            row = self._rows.pop(0)
            return SimpleNamespace(scalar_one_or_none=lambda: row)

        async def flush(self):
            return None

    seen: list[bool] = []

    class _Walker:
        def __init__(self, *_a, **_k):
            return None

        async def run_burst(self):
            seen.append(models_pinned())
            return SimpleNamespace(kind="completed", error=None)

    monkeypatch.setattr(flow_runner, "FlowWalker", _Walker)
    execution = SimpleNamespace(payload={"run_id": str(run.id)})
    result = await FlowAdapter().execute(AdapterContext(db=_DB(), worker_id="w1"), execution)

    assert result.kind == "completed"
    assert seen == [recorded]
    assert models_pinned() is False


# ── delegated tasks and assignment runs ─────────────────────────────────────


def test_a_delegated_task_carries_the_pin_to_its_worker():
    from app.services.orchestration_adapters.sub_agent import SubAgentAdapter
    from app.services.sub_agent import create_sub_agent_task

    assert "MODELS_PINNED_KEY: models_pinned()" in inspect.getsource(create_sub_agent_task)
    assert "pinned_models(queued_models_pinned(payload))" in inspect.getsource(SubAgentAdapter.execute)


async def _trigger(monkeypatch, trigger_context: dict | None) -> dict | None:
    """``trigger_assignment`` with its I/O stubbed: answers the trigger context the run records."""
    from app.services import assignment_engine

    async def _ai_on(_assignment) -> bool:
        return False

    async def _create_execution(_db, **_kwargs):
        return SimpleNamespace(id=uuid.uuid4())

    async def _wake():
        return None

    monkeypatch.setattr(assignment_engine, "_refuse_if_ai_disabled", _ai_on)
    monkeypatch.setattr(assignment_engine, "create_execution", _create_execution)
    monkeypatch.setattr(assignment_engine, "notify_orchestration_wake", _wake)
    assignment = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name="Enrich",
        enabled=True,
        delay=None,
        timeout_seconds=300,
        max_iterations=None,
        user_id=uuid.uuid4(),
        run_as_user_id=None,
        run_as_all_users=False,
        is_company_managed=True,
    )
    # The run acts as the agent's owner: no person's lane to mark.
    agent = SimpleNamespace(enabled=True, name="Enricher", max_iterations=None, user_id=assignment.user_id)
    db = _CaptureDB()
    await assignment_engine.trigger_assignment(
        assignment, agent, payload={"input": "x"}, db=db, trigger_context=trigger_context
    )
    (run,) = db.added
    return run.trigger_context


@pytest.mark.asyncio
async def test_an_assignment_started_inside_the_pin_carries_it(monkeypatch):
    """A flow's ``action.trigger_assignment`` node, whose run the flow waits on."""
    context = {"type": "flow", "flow_node_id": "n1"}
    assert await _trigger(monkeypatch, dict(context)) == context
    with pinned_models():
        assert await _trigger(monkeypatch, dict(context)) == {**context, MODELS_PINNED_KEY: True}
        assert await _trigger(monkeypatch, None) == {MODELS_PINNED_KEY: True}


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False], ids=["pinned", "other"])
async def test_the_assignment_worker_reopens_the_pin(monkeypatch, recorded):
    from app.services import assignment_engine
    from app.services.orchestration_adapters.assignment import AssignmentAdapter
    from app.services.orchestration_adapters.base import AdapterContext
    from tests.agentic_gate_stub import stub_agentic_gate

    stub_agentic_gate(monkeypatch)
    context = {"type": "flow", **({MODELS_PINNED_KEY: True} if recorded else {})}
    run = SimpleNamespace(status="completed", error=None)

    class _DB:
        def in_transaction(self):
            return False

        async def execute(self, stmt, *_a, **_k):
            columns = [c.get("name") for c in getattr(stmt, "column_descriptions", [])]
            value = context if columns == ["trigger_context"] else None if columns == ["trigger_payload"] else run
            return SimpleNamespace(scalar_one_or_none=lambda: value)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    seen: list[bool] = []

    async def _execute(_run_id, **_kwargs):
        seen.append(models_pinned())

    monkeypatch.setattr(assignment_engine, "execute_assignment_run", _execute)
    execution = SimpleNamespace(payload={"run_id": str(uuid.uuid4())})
    await AssignmentAdapter().execute(AdapterContext(db=_DB(), worker_id="w1"), execution)

    assert seen == [recorded]
    assert models_pinned() is False
