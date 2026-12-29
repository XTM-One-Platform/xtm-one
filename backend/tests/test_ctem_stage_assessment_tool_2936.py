# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#2936: the agents read the stage assessments their personas rely on."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.seed import SEED_DATA_DIR
from app.api.v1 import ctem_metrics
from app.services.builtin_tools import ctem_stage_assessment as tool_mod
from app.services.builtin_tools.ctem_stage_assessment import (
    STAGE_ASSESSMENT_TOOL,
    build_ctem_stage_assessment_tools,
)
from app.services.ctem.core.scoring import STAGE_KEYS

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _run(days_ago: int, summary: dict[str, Any] | None, *, user: uuid.UUID) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user,
        created_at=NOW - timedelta(days=days_ago),
        result_summary=json.dumps(summary) if summary is not None else None,
        status="completed",
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """The session the tool opens: the person, and the runs of the query (already user-filtered)."""

    def __init__(self, user: Any, rows: list[Any]) -> None:
        self.user = user
        self.rows = rows

    async def get(self, _model: Any, key: Any) -> Any:
        return self.user if self.user is not None and key == self.user.id else None

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self.rows)

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    me = SimpleNamespace(id=uuid.uuid4(), ctem_vertical="cyber", ctem_stage_agent_ids=None)
    agent = SimpleNamespace(id=uuid.uuid4(), name="CTEM Mobilization Analyst", slug="ctem-mobilization-analyst")
    state = SimpleNamespace(user=me, agent=agent, rows=[], ee=True, generating=False, asked=[])

    async def _resolve(_db: Any, stage: str, vertical: str, user: Any) -> Any:
        state.asked.append((stage, vertical, user.id))
        return state.agent

    async def _ee(_db: Any) -> bool:
        return bool(state.ee)

    async def _active(*_a: Any, **_k: Any) -> bool:
        return bool(state.generating)

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ctem_metrics, "resolve_stage_agent", _resolve)
    monkeypatch.setattr(ctem_metrics, "_user_has_active_briefing_run", _active)
    monkeypatch.setattr(ctem_metrics, "_latest_run_not_assessable", _none)
    monkeypatch.setattr(ctem_metrics, "_latest_run_no_module_account", _none)
    monkeypatch.setattr(ctem_metrics, "_ai_lock_status", _none)
    monkeypatch.setattr(
        ctem_metrics, "_assessment_is_stale", lambda at: at is not None and at < NOW - timedelta(days=7)
    )
    monkeypatch.setattr("app.api.v1.platform.ee_features_enabled", _ee)
    monkeypatch.setattr("app.core.database.async_session", lambda: _Db(state.user, state.rows))
    return state


async def _call(user_id: str, **kwargs: Any) -> str:
    _defs, executor = build_ctem_stage_assessment_tools(user_id=user_id)
    handler = executor.handler(STAGE_ASSESSMENT_TOOL)
    assert handler is not None
    return str(await handler(**kwargs))


def _assessment(score: str, *, vertical: str = "cyber") -> dict[str, Any]:
    return {
        "stage": "remediation",
        "vertical": vertical,
        "headline": f"h-{score}",
        "assessment": "a",
        "score_read": score,
        "recommended_action": "r",
    }


async def test_two_runs_come_back_newest_first_with_their_dates(world: SimpleNamespace) -> None:
    me = world.user.id
    world.rows = [_run(1, _assessment("good"), user=me), _run(8, _assessment("fair"), user=me)]
    body = json.loads(await _call(str(me), stage="remediation", history=2))
    assert body["status"] == "ready" and body["vertical"] == "cyber"
    assert [a["assessment"]["score_read"] for a in body["assessments"]] == ["good", "fair"]
    assert body["assessments"][0]["generated_at"] == (NOW - timedelta(days=1)).isoformat()
    assert [a["stale"] for a in body["assessments"]] == [False, True]
    assert world.asked == [("remediation", "cyber", me)]


async def test_history_defaults_to_the_newest_alone(world: SimpleNamespace) -> None:
    me = world.user.id
    world.rows = [_run(1, _assessment("good"), user=me), _run(8, _assessment("fair"), user=me)]
    body = json.loads(await _call(str(me), stage="remediation"))
    assert len(body["assessments"]) == 1


async def test_a_stage_never_assessed_is_pending_never_a_score(world: SimpleNamespace) -> None:
    body = json.loads(await _call(str(world.user.id), stage="scoping", history=3))
    assert body["status"] == "pending" and body["assessments"] == []
    assert "not assessed yet" in body["why_empty"]


async def test_an_unreadable_newest_run_is_skipped_as_the_route_does(world: SimpleNamespace) -> None:
    me = world.user.id
    world.rows = [
        _run(0, None, user=me),
        _run(0, {"not": "an assessment"}, user=me),
        _run(3, _assessment("good"), user=me),
    ]
    body = json.loads(await _call(str(me), stage="remediation", history=5))
    assert [a["assessment"]["score_read"] for a in body["assessments"]] == ["good"]


async def test_another_vertical_is_not_returned_for_this_one(world: SimpleNamespace) -> None:
    me = world.user.id
    world.rows = [_run(1, _assessment("good", vertical="fimi"), user=me), _run(2, _assessment("fair"), user=me)]
    body = json.loads(await _call(str(me), stage="remediation", history=2))
    assert [a["assessment"]["vertical"] for a in body["assessments"]] == ["cyber"]


async def test_locked_and_unknown_people_and_stages_read_nothing(world: SimpleNamespace) -> None:
    world.ee = False
    assert json.loads(await _call(str(world.user.id), stage="validation"))["status"] == "ee_locked"
    # Another person's id finds no person in this session: their runs are never read.
    assert (await _call(str(uuid.uuid4()), stage="validation")).startswith("No user")
    assert (await _call("", stage="validation")).startswith("No user")
    assert (await _call(str(world.user.id), stage="mobilisation")).startswith("stage must be one of")


async def test_a_run_in_flight_answers_generating_with_the_cached_one(world: SimpleNamespace) -> None:
    me = world.user.id
    world.generating = True
    world.rows = [_run(2, _assessment("good"), user=me)]
    body = json.loads(await _call(str(me), stage="remediation"))
    assert body["status"] == "generating" and len(body["assessments"]) == 1


def test_the_definition_is_a_bounded_read() -> None:
    (definition,), _ = build_ctem_stage_assessment_tools(user_id="")
    assert definition.name == STAGE_ASSESSMENT_TOOL and definition.source == "builtin:ctem"
    assert definition.input_schema["properties"]["history"]["maximum"] == tool_mod.MAX_HISTORY
    assert definition.input_schema["required"] == ["stage"]


def test_the_definition_names_the_stage_keys_it_accepts() -> None:
    """#6667: the caller reads the keys before the call, and whose stage remediation is."""
    (definition,), _ = build_ctem_stage_assessment_tools(user_id="")
    assert definition.input_schema["properties"]["stage"]["enum"] == list(STAGE_KEYS)
    assert "remediation is the Mobilization Analyst's stage" in definition.description


async def test_an_unknown_stage_is_refused_with_the_keys(world: SimpleNamespace) -> None:
    """#6667: a model can ignore the enum, and the analyst's name is not an alias of its stage."""
    answer = await _call(str(world.user.id), stage="mobilization")
    assert answer == f"stage must be one of: {', '.join(STAGE_KEYS)}."
    assert world.asked == []


def _persona_text(agent: dict[str, Any]) -> str:
    persona = agent.get("persona") or ""
    path = SEED_DATA_DIR / "agent_persona" / f"{persona}.md"
    return path.read_text(encoding="utf-8") if "\n" not in persona and path.is_file() else persona


def _holds_the_tool(agent: dict[str, Any]) -> bool:
    if "ctem" not in (agent.get("builtin_tool_ids") or []):
        return False
    allowed = (agent.get("builtin_allowed_tools") or {}).get("ctem")
    return allowed is None or STAGE_ASSESSMENT_TOOL in allowed


def test_every_seeded_agent_whose_persona_names_stage_assessments_holds_the_tool() -> None:
    from app.agents.builtin_agents import BUILTIN_AGENTS

    naming = [a for a in BUILTIN_AGENTS if "stage assessment" in _persona_text(a).lower()]
    assert any(a["slug"] == "ctem-posture-orchestrator" for a in naming)
    missing = [a["slug"] for a in naming if not _holds_the_tool(a)]
    assert missing == []


def test_the_loop_orchestrator_and_the_stage_analysts_hold_it_scoped() -> None:
    from app.agents.builtin_agents import _STAGE_AGENTS, BUILTIN_AGENTS
    from app.services.builtin_tools.ctem_settings import INVENTORY_SUMMARY_TOOL
    from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

    loop = next(a for a in BUILTIN_AGENTS if a["slug"] == "ctem-threat-response-orchestrator")
    assert _holds_the_tool(loop)
    for analyst in _STAGE_AGENTS:
        assert _holds_the_tool(analyst), analyst["slug"]
        # The inventory reads, no write (#5331).
        # Every stage reads the case named as the reason by the posture event
        # refresh (#5718, #5893); prioritization reads the open cases (#5405).
        expected: dict[str, list[str]] = {
            "ctem": [STAGE_ASSESSMENT_TOOL, "get_ctem_case", "list_ctem_cases"],
            "inventory": [*INVENTORY_QUERY_TOOLS, INVENTORY_SUMMARY_TOOL],
        }
        if analyst["slug"] == "ctem-discovery-analyst":  # the outside lens too (#4880), signals tile (#5222)
            expected["signals"] = ["list_ctem_attack_surface_passes"]
        assert analyst["builtin_allowed_tools"] == expected
        assert STAGE_ASSESSMENT_TOOL in analyst["persona"]
