"""Flow agents: an agent whose every turn runs a flow (#4749).

``Agent.llm_model_source = "flow"`` makes each turn of the agent start a run of
the flow ``config.flow.flow_id`` names, with the message as its input, and
answer the run's final output. A connected platform calls agents only, so this
is how an OpenCTI playbook step hands a whole bundle to a flow. These tests pin
the configuration rules, the input the flow receives, the wait, the timeout and
the failures, the agent chat hub every path goes through, and the REST and
builder validation.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import true

from app.llm.agent_model import AgentModelSelection, agent_model_selection, normalize_llm_model_source
from app.services import flow_agent
from app.services.flow_agent import (
    DEFAULT_TIMEOUT_SECONDS,
    FLOW_AGENT_TRIGGER_SOURCE,
    FlowAgentConfigError,
    flow_input,
    parse_flow_agent_config,
    run_flow_turn,
)

_FLOW_ID = uuid.UUID("00000000-0000-0000-0000-0000000f1047")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-00000000a11c")
_RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000004a1")

_BUNDLE = {
    "type": "bundle",
    "id": "bundle--4f0b1d3c-0000-4000-8000-000000000001",
    "objects": [
        {"type": "indicator", "id": "indicator--00000000-0000-4000-8000-000000000001", "name": "a.test"},
        {"type": "indicator", "id": "indicator--00000000-0000-4000-8000-000000000002", "name": "b.test"},
    ],
}


def _playbook_message() -> str:
    return "Re-check these indicators.\n--- STIX BUNDLE ---\n" + json.dumps(_BUNDLE, indent=2)


def _config(**flow) -> dict:
    return {"flow": {"flow_id": str(_FLOW_ID), **flow}}


def _agent(**overrides) -> SimpleNamespace:
    defaults = dict(
        id=uuid.UUID("00000000-0000-0000-0000-0000000a9e47"),
        name="Decay batch",
        slug="decay-batch",
        is_builtin=False,
        skip_llm=False,
        prepare_tool_ref=None,
        finalize_tool_ref=None,
        llm_provider=None,
        llm_provider_id=None,
        llm_model=None,
        llm_model_source="flow",
        persona="",
        config=_config(),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_a_valid_configuration_waits_by_default():
    config = parse_flow_agent_config(_config())

    assert config.flow_id == _FLOW_ID
    assert config.wait is True
    assert config.timeout_seconds == DEFAULT_TIMEOUT_SECONDS


def test_a_configuration_can_skip_the_wait_and_set_its_timeout():
    config = parse_flow_agent_config(_config(wait=False, timeout_seconds=60))

    assert (config.wait, config.timeout_seconds) == (False, 60)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({}, "needs config.flow"),
        ({"flow": {"flow_id": "nope"}}, "must be the id of a flow"),
        (_config(wait="yes"), "wait must be true or false"),
        (_config(timeout_seconds=1), "timeout_seconds must be"),
        (_config(timeout_seconds=True), "timeout_seconds must be"),
        (_config(timeout_seconds=10**9), "timeout_seconds must be"),
    ],
)
def test_an_unusable_configuration_is_refused_with_its_reason(config, message):
    with pytest.raises(FlowAgentConfigError, match=message):
        parse_flow_agent_config(config)


@pytest.mark.asyncio
async def test_a_flow_agent_selects_no_chat_model():
    assert await agent_model_selection(None, _agent()) == AgentModelSelection(None, None, None)  # type: ignore[arg-type]


def test_an_imported_flow_source_is_kept():
    assert normalize_llm_model_source("flow") == "flow"


# ---------------------------------------------------------------------------
# The flow's input
# ---------------------------------------------------------------------------


def test_a_playbook_bundle_reaches_the_flow_whole_with_its_instructions():
    provided = flow_input(_playbook_message())

    assert provided["document"] == _BUNDLE
    assert provided["instructions"] == "Re-check these indicators."
    assert provided["prompt"] == "Re-check these indicators."
    # The document is stored once.
    assert "message" not in provided


def test_a_plain_message_reaches_the_flow_as_its_message():
    assert flow_input("Summarise today's alerts.") == {
        "message": "Summarise today's alerts.",
        "prompt": "Summarise today's alerts.",
    }


# ---------------------------------------------------------------------------
# The turn
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _FakeDb:
    """The reads ``run_flow_turn`` makes: the user, the flow, the run's status."""

    def __init__(self, *, flow: Any, statuses: list[str], run: Any) -> None:
        self.flow = flow
        self.statuses = list(statuses)
        self.run = run
        self.commits = 0

    async def get(self, model: Any, ident: Any, **_kw: Any) -> Any:
        if model.__name__ == "User":
            return SimpleNamespace(id=ident, is_admin=False) if ident == _USER_ID else None
        return self.run

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self.flow)

    async def scalar(self, _stmt: Any) -> Any:
        return self.statuses.pop(0) if self.statuses else self.run.status

    async def commit(self) -> None:
        self.commits += 1


def _flow(**overrides) -> SimpleNamespace:
    defaults = dict(
        id=_FLOW_ID,
        name="Decay batch",
        status="active",
        graph={"nodes": [{"id": "t", "kind": "trigger.manual", "config": {}}], "edges": []},
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _patch_engine(monkeypatch, *, output: str = '{"type": "bundle"}') -> dict[str, Any]:
    seen: dict[str, Any] = {"stopped": False}

    async def _create_flow_run(_db, flow, **kwargs):
        seen["create"] = kwargs
        seen["flow"] = flow
        return SimpleNamespace(id=_RUN_ID)

    async def _final_step_output(_db, run_id):
        seen["output_of"] = run_id
        return output

    async def _stop_flow_run(_db, run, **_kw):
        seen["stopped"] = True
        return True

    monkeypatch.setattr("app.services.flow_runner.create_flow_run", _create_flow_run)
    monkeypatch.setattr("app.services.flow_runner.final_step_output", _final_step_output)
    monkeypatch.setattr("app.services.flow_runner.stop_flow_run", _stop_flow_run)
    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", AsyncMock())
    monkeypatch.setattr("app.core.database.release_db_connection_before_loop", AsyncMock())
    monkeypatch.setattr("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr("app.api.v1.helpers.user_visible_filter", lambda *_a, **_kw: true())
    monkeypatch.setattr(flow_agent, "POLL_SECONDS", 0)
    return seen


@pytest.mark.asyncio
async def test_a_turn_runs_the_flow_on_the_bundle_and_answers_its_output(monkeypatch):
    seen = _patch_engine(monkeypatch, output='{"type": "bundle", "objects": []}')
    db = _FakeDb(flow=_flow(), statuses=["running", "completed"], run=SimpleNamespace(status="completed"))

    turn = await run_flow_turn(db, _agent(), text=_playbook_message(), user_id=str(_USER_ID))  # type: ignore[arg-type]

    assert not turn.error, turn.content
    assert turn.content == '{"type": "bundle", "objects": []}'
    assert turn.run_id == _RUN_ID
    create = seen["create"]
    assert create["user_id"] == _USER_ID
    assert create["trigger_type"] == "manual"
    assert create["trigger_payload"]["payload"]["document"] == _BUNDLE
    assert create["trigger_payload"]["prompt"] == "Re-check these indicators."
    assert create["trigger_context"]["source"] == FLOW_AGENT_TRIGGER_SOURCE
    assert seen["output_of"] == _RUN_ID


@pytest.mark.asyncio
async def test_a_turn_without_wait_answers_the_run_at_once(monkeypatch):
    seen = _patch_engine(monkeypatch)
    db = _FakeDb(flow=_flow(), statuses=[], run=SimpleNamespace(status="running"))

    turn = await run_flow_turn(db, _agent(config=_config(wait=False)), text="go", user_id=str(_USER_ID))  # type: ignore[arg-type]

    assert not turn.error
    assert str(_RUN_ID) in turn.content
    assert "output_of" not in seen


@pytest.mark.asyncio
async def test_a_run_past_the_timeout_is_stopped_and_the_turn_fails(monkeypatch):
    seen = _patch_engine(monkeypatch)
    ticks = [0.0]

    def _monotonic() -> float:
        # The deadline is read first; every later read is past it.
        now = ticks[0]
        ticks[0] = 100.0
        return now

    monkeypatch.setattr(flow_agent, "time", SimpleNamespace(monotonic=_monotonic))
    db = _FakeDb(flow=_flow(), statuses=["running", "running"], run=SimpleNamespace(status="running"))

    turn = await run_flow_turn(  # type: ignore[arg-type]
        db, _agent(config=_config(timeout_seconds=10)), text="go", user_id=str(_USER_ID)
    )

    assert turn.error
    assert "did not finish within 10 seconds" in turn.content
    assert turn.run_started
    assert seen["stopped"] is True


@pytest.mark.asyncio
async def test_a_failed_run_fails_the_turn_with_its_error(monkeypatch):
    _patch_engine(monkeypatch)
    db = _FakeDb(flow=_flow(), statuses=["failed"], run=SimpleNamespace(status="failed", error="node 'Decide' failed"))

    turn = await run_flow_turn(db, _agent(), text="go", user_id=str(_USER_ID))  # type: ignore[arg-type]

    assert turn.error
    assert "node 'Decide' failed" in turn.content
    assert turn.run_started


@pytest.mark.asyncio
async def test_a_run_with_no_output_fails_the_turn(monkeypatch):
    _patch_engine(monkeypatch, output="  ")
    db = _FakeDb(flow=_flow(), statuses=["completed"], run=SimpleNamespace(status="completed"))

    turn = await run_flow_turn(db, _agent(), text="go", user_id=str(_USER_ID))  # type: ignore[arg-type]

    assert turn.error
    assert "ended with no output" in turn.content


@pytest.mark.parametrize(
    ("flow", "user_id", "message"),
    [
        (None, str(_USER_ID), "not found, or not shared with you"),
        (_flow(status="draft"), str(_USER_ID), "is not active"),
        (_flow(graph={"nodes": [], "edges": []}), str(_USER_ID), "has no trigger node"),
        (_flow(), "anon-participant", "has none"),
        (_flow(), "00000000-0000-0000-0000-00000000dead", "has none"),
    ],
)
@pytest.mark.asyncio
async def test_a_turn_refused_before_a_run_says_why_and_starts_nothing(monkeypatch, flow, user_id, message):
    seen = _patch_engine(monkeypatch)
    db = _FakeDb(flow=flow, statuses=[], run=None)

    turn = await run_flow_turn(db, _agent(), text="go", user_id=user_id)  # type: ignore[arg-type]

    assert turn.error
    assert message in turn.content
    assert not turn.run_started
    assert "create" not in seen


# ---------------------------------------------------------------------------
# The agent chat hub
# ---------------------------------------------------------------------------


async def _chat(agent, turn: flow_agent.FlowTurn, *, error_out=None, handover_context=None):
    import app.services.agent_chat as agent_chat_mod

    get_llm = AsyncMock(side_effect=AssertionError("a flow agent must not resolve a chat model"))
    run_turn = AsyncMock(return_value=turn)
    with (
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.services.quota.refund_agentic_usage", new=AsyncMock()) as refund,
        patch("app.llm.router.get_llm_for_user", new=get_llm),
        patch("app.services.flow_agent.run_flow_turn", new=run_turn),
    ):
        result = await agent_chat_mod.run_agent_chat(
            db=object(),  # type: ignore[arg-type]
            user_id="anon-participant",
            agent=agent,  # type: ignore[arg-type]
            history=[],
            user_message="the bundle",
            error_out=error_out,
            handover_context=handover_context,
        )
    get_llm.assert_not_awaited()
    return result, run_turn, refund


@pytest.mark.asyncio
async def test_agent_chat_answers_a_flow_agent_with_its_run_output():
    (text, transfer), run_turn, _refund = await _chat(_agent(), flow_agent.FlowTurn(content="the new bundle"))

    assert (text, transfer) == ("the new bundle", None)
    assert run_turn.await_args.kwargs["text"] == "the bundle"


@pytest.mark.asyncio
async def test_a_consulted_flow_agent_runs_on_what_the_caller_sent():
    _, run_turn, _refund = await _chat(
        _agent(), flow_agent.FlowTurn(content="ok"), handover_context={"source_agent_response": "the dossier"}
    )

    assert run_turn.await_args.kwargs["text"] == "the dossier"


@pytest.mark.asyncio
async def test_agent_chat_reports_a_failed_flow_turn_in_the_envelope():
    from app.services.flow_agent import FLOW_AGENT_FAILED_CODE

    error_out: dict = {}
    turn = flow_agent.FlowTurn(content="Error: the flow 'X' is not active.", error=True)

    (text, _), _run, _refund = await _chat(_agent(), turn, error_out=error_out)

    assert text == "Error: the flow 'X' is not active."
    assert error_out["error_code"] == FLOW_AGENT_FAILED_CODE


# ---------------------------------------------------------------------------
# Validation on the REST routes and in the builder
# ---------------------------------------------------------------------------


def test_a_body_takes_the_flow_source_and_refuses_a_model_with_it():
    from pydantic import ValidationError

    from app.api.v1.schemas.agent import CreateAgentRequest, UpdateAgentRequest

    assert CreateAgentRequest(name="Batch", llm_model_source="flow").llm_model_source == "flow"
    with pytest.raises(ValidationError) as exc_info:
        UpdateAgentRequest(llm_model_source="flow", llm_model="gpt-5")
    assert "the flow config.flow names" in str(exc_info.value)


def test_the_rest_check_refuses_a_flow_agent_without_a_flow():
    from fastapi import HTTPException

    from app.api.v1.agents import _check_decision_config

    with pytest.raises(HTTPException) as exc_info:
        _check_decision_config("flow", {})
    assert exc_info.value.status_code == 422
    _check_decision_config("flow", _config())


@pytest.mark.asyncio
async def test_the_rest_check_refuses_a_flow_the_user_cannot_see(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1.agents import _check_flow_agent_flow

    monkeypatch.setattr("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[]))
    user = SimpleNamespace(id=_USER_ID, is_admin=False)
    hidden = SimpleNamespace(scalar=AsyncMock(return_value=None))
    seen = SimpleNamespace(scalar=AsyncMock(return_value=_FLOW_ID))

    with pytest.raises(HTTPException) as exc_info:
        await _check_flow_agent_flow(hidden, user, "flow", _config())  # type: ignore[arg-type]
    assert exc_info.value.status_code == 422
    await _check_flow_agent_flow(seen, user, "flow", _config())  # type: ignore[arg-type]
    await _check_flow_agent_flow(hidden, user, "decision", {})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_builder_makes_a_flow_agent(monkeypatch):
    from app.models.agent import Agent
    from tests.test_agent_routing_model_source import _builder_update

    agent = Agent(id=uuid.uuid4(), name="Batch", llm_model="gpt-5")

    result, commits = await _builder_update(monkeypatch, agent, llm_model_source="flow", config=json.dumps(_config()))

    assert not result.is_error, result.content
    assert agent.llm_model_source == "flow"
    assert agent.llm_model is None
    assert commits == 1


@pytest.mark.asyncio
async def test_the_builder_refuses_a_flow_agent_without_a_flow(monkeypatch):
    from app.models.agent import Agent
    from tests.test_agent_routing_model_source import _builder_update

    agent = Agent(id=uuid.uuid4(), name="Batch", llm_model="gpt-5", config={})

    result, commits = await _builder_update(monkeypatch, agent, llm_model_source="flow")

    assert "needs config.flow" in result.content
    assert commits == 0

