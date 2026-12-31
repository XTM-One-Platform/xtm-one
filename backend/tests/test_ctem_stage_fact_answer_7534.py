# SPDX-License-Identifier: Apache-2.0
"""#7534: an analyst's answer to one question never replaces the stage assessment.

The analyst says which kind of answer it gives (``is_stage_assessment``); the
route and the agents' tool serve the latest result that is an assessment.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import ValidationError, validate

from app.agents.builtin_agents import (
    _CTEM_POSTURE_ORCHESTRATOR_PERSONA,
    _STAGE_AGENTS,
    _STAGE_ASSESSMENT_SCHEMA,
    _STAGE_DEFS,
    _stage_prompt,
)
from app.agents.seed import _sync_agent_fields
from app.api.v1 import ctem_metrics
from app.models.agent import Agent
from app.services.builtin_tools.ctem_stage_assessment import (
    STAGE_ASSESSMENT_TOOL,
    build_ctem_stage_assessment_tools,
)

NOW = datetime(2026, 12, 31, 18, 0, tzinfo=UTC)


def _result(headline: str, score: str = "at_risk", **extra: Any) -> dict[str, Any]:
    return {
        "stage": "discovery",
        "vertical": "cyber",
        "headline": headline,
        "assessment": "a",
        "score_read": score,
        "recommended_action": "r",
        **extra,
    }


def _run(days_ago: int, result: dict[str, Any]) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        created_at=NOW - timedelta(days=days_ago),
        result_summary=json.dumps(result),
        status="completed",
        stop_reason=None,
        integration_auth_failures=None,
    )


def _fact(days_ago: int = 0, **extra: Any) -> Any:
    return _run(days_ago, _result("fact", "unknown", is_stage_assessment=False, **extra))


class _Db:
    """The runs of the query, newest first, and the acting person."""

    def __init__(self, user: Any, rows: list[Any]) -> None:
        self.user = user
        self.rows = rows

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.user

    async def execute(self, _query: Any) -> _Db:
        return self

    def scalars(self) -> _Db:
        return self

    def all(self) -> list[Any]:
        return self.rows

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    user = SimpleNamespace(id=uuid.uuid4(), ctem_vertical="cyber", ctem_stage_agent_ids=None)
    agent = SimpleNamespace(
        id=uuid.uuid4(), name="CTEM Discovery Analyst", slug="ctem-discovery-analyst", is_builtin=True
    )
    state = SimpleNamespace(user=user, rows=[])

    async def _agent(*_a: Any, **_k: Any) -> Any:
        return agent

    async def _true(*_a: Any, **_k: Any) -> bool:
        return True

    async def _false(*_a: Any, **_k: Any) -> bool:
        return False

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ctem_metrics, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ctem_metrics, "resolve_stage_agent", _agent)
    monkeypatch.setattr(ctem_metrics, "_user_has_active_briefing_run", _false)
    monkeypatch.setattr(ctem_metrics, "_latest_run_not_assessable", _none)
    monkeypatch.setattr(ctem_metrics, "_latest_run_no_module_account", _none)
    monkeypatch.setattr(ctem_metrics, "_ai_lock_status", _none)
    monkeypatch.setattr(
        ctem_metrics, "_assessment_is_stale", lambda at: at is not None and at < NOW - timedelta(days=7)
    )
    monkeypatch.setattr("app.api.v1.platform.ee_features_enabled", _true)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Db(state.user, state.rows))
    return state


async def _route(world: SimpleNamespace) -> dict[str, Any]:
    db: Any = _Db(world.user, world.rows)
    return await ctem_metrics.ctem_stage_assessment("discovery", vertical="cyber", db=db, user=world.user)


async def _tool(world: SimpleNamespace, history: int = 1) -> dict[str, Any]:
    _defs, executor = build_ctem_stage_assessment_tools(user_id=str(world.user.id))
    handler = executor.handler(STAGE_ASSESSMENT_TOOL)
    assert handler is not None
    return json.loads(str(await handler(stage="discovery", history=history)))


async def test_the_older_assessment_is_served_with_its_own_date_and_staleness(world: SimpleNamespace) -> None:
    world.rows = [_fact(), _run(9, _result("real"))]
    at = (NOW - timedelta(days=9)).isoformat()

    route = await _route(world)
    assert route["status"] == "ready"
    assert (route["assessment"]["headline"], route["assessment"]["score_read"]) == ("real", "at_risk")
    assert (route["generated_at"], route["stale"]) == (at, True)
    # The fact read is not a refresh that failed.
    assert route["refresh_failed"] is None

    (served,) = (await _tool(world))["assessments"]
    assert (served["assessment"]["headline"], served["generated_at"], served["stale"]) == ("real", at, True)


async def test_the_history_never_lists_a_fact_read(world: SimpleNamespace) -> None:
    world.rows = [_fact(), _run(1, _result("newer")), _fact(2), _run(8, _result("older"))]
    body = await _tool(world, history=2)
    assert [a["assessment"]["headline"] for a in body["assessments"]] == ["newer", "older"]


@pytest.mark.parametrize("vertical", ["cyber", None])
async def test_with_only_a_fact_read_the_stage_is_pending(world: SimpleNamespace, vertical: str | None) -> None:
    world.rows = [_fact(vertical=vertical)]
    route = await _route(world)
    assert (route["status"], route["assessment"], route["generated_at"]) == ("pending", None, None)
    body = await _tool(world, history=2)
    assert (body["status"], body["assessments"]) == ("pending", [])


@pytest.mark.parametrize("extra", [{}, {"is_stage_assessment": True}, {"is_stage_assessment": None}])
async def test_an_assessment_that_could_not_score_is_served_as_before(
    world: SimpleNamespace, extra: dict[str, Any]
) -> None:
    world.rows = [_run(0, _result("unscored", "unknown", **extra)), _run(3, _result("real"))]
    assert (await _route(world))["assessment"]["headline"] == "unscored"
    assert (await _tool(world))["assessments"][0]["assessment"]["headline"] == "unscored"


def test_the_field_is_an_optional_boolean_of_the_schema() -> None:
    validate(_result("real"), _STAGE_ASSESSMENT_SCHEMA)
    validate(_result("fact", "unknown", is_stage_assessment=False), _STAGE_ASSESSMENT_SCHEMA)
    with pytest.raises(ValidationError):
        validate(_result("fact", is_stage_assessment="no"), _STAGE_ASSESSMENT_SCHEMA)


@pytest.mark.parametrize("data", _STAGE_AGENTS, ids=lambda d: d["slug"])
def test_a_platform_already_seeded_receives_the_rule_and_the_field(data: dict[str, Any]) -> None:
    agent = Agent(slug=data["slug"], name=data["name"], persona="earlier persona", output_schema={"type": "object"})
    _sync_agent_fields(agent, data)
    assert "set is_stage_assessment to false" in (agent.persona or "")
    assert "The JSON you return IS the stored assessment of this stage" in (agent.persona or "")
    assert agent.output_schema is not None
    assert agent.output_schema["properties"]["is_stage_assessment"]["type"] == "boolean"


def test_a_scheduled_or_refreshed_assessment_is_never_offered_the_exception() -> None:
    for d in _STAGE_DEFS:
        assert "is_stage_assessment" not in _stage_prompt(d), d["key"]


def test_the_posture_orchestrator_names_the_field_when_it_asks_for_one_fact() -> None:
    assert "set is_stage_assessment to false" in _CTEM_POSTURE_ORCHESTRATOR_PERSONA
