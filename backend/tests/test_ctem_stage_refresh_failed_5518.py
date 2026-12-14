# SPDX-License-Identifier: Apache-2.0
"""#5518: a stage run degraded by a module 401 / 403 that could not assess the
stage never replaces the member's earlier valid assessment.

The newer run is passed over, the earlier assessment stays ``ready`` and the
card carries a ``refresh_failed`` hint saying why the refresh did not land.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1 import ctem_metrics

NOW = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)

_OAEV_FAILURE = [
    {
        "integration": "openaev",
        "status": "403",
        "first_tool": "manage_openaev_channel",
        "tools": ["manage_openaev_channel"],
        "readable": True,
    }
]


def _assessment(stage: str, score: str) -> dict[str, Any]:
    return {
        "stage": stage,
        "vertical": "cyber",
        "headline": f"h-{score}",
        "assessment": "a",
        "score_read": score,
        "recommended_action": "r",
    }


def _run(minutes_ago: int, summary: dict[str, Any], failures: list[dict[str, Any]] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        created_at=NOW - timedelta(minutes=minutes_ago),
        result_summary=json.dumps(summary),
        status="completed",
        stop_reason=None,
        integration_auth_failures=failures,
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self.rows)


@pytest.fixture
def stage_world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    agent = SimpleNamespace(
        id=uuid.uuid4(), name="CTEM Prioritization Analyst", slug="ctem-prioritization-analyst", is_builtin=True
    )

    async def _resolve(*_a: Any, **_k: Any) -> Any:
        return agent

    async def _true(*_a: Any, **_k: Any) -> bool:
        return True

    async def _false(*_a: Any, **_k: Any) -> bool:
        return False

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ctem_metrics, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ctem_metrics, "resolve_stage_agent", _resolve)
    monkeypatch.setattr(ctem_metrics, "_user_has_active_briefing_run", _false)
    monkeypatch.setattr(ctem_metrics, "_latest_run_not_assessable", _none)
    monkeypatch.setattr(ctem_metrics, "_latest_run_no_module_account", _none)
    monkeypatch.setattr(ctem_metrics, "_ai_lock_status", _none)
    monkeypatch.setattr(ctem_metrics, "_assessment_is_stale", lambda _at: False)
    monkeypatch.setattr("app.api.v1.platform.ee_features_enabled", _true)
    user = SimpleNamespace(id=uuid.uuid4(), ctem_vertical="cyber", ctem_stage_agent_ids=None)
    return SimpleNamespace(user=user, agent=agent)


async def _get(world: SimpleNamespace, stage: str, rows: list[Any]) -> dict[str, Any]:
    return await ctem_metrics.ctem_stage_assessment(stage, vertical="cyber", db=_Db(rows), user=world.user)


@pytest.mark.parametrize("stage", ["prioritization", "validation"])
async def test_newer_not_assessable_run_keeps_the_earlier_assessment(stage_world: SimpleNamespace, stage: str) -> None:
    rows = [
        _run(5, _assessment(stage, "unknown"), _OAEV_FAILURE),
        _run(60, _assessment(stage, "good")),
    ]
    out = await _get(stage_world, stage, rows)
    assert out["status"] == "ready"
    assert out["assessment"]["score_read"] == "good"
    hint = out["refresh_failed"]
    assert hint is not None
    assert hint["reason"] == "integration_access"
    assert hint["integration_auth_failures"] == _OAEV_FAILURE
    assert hint["at"] == (NOW - timedelta(minutes=5)).isoformat()
    assert out["stale"] is False


async def test_a_degraded_run_that_still_assessed_replaces_it(stage_world: SimpleNamespace) -> None:
    rows = [
        _run(5, _assessment("prioritization", "fair"), _OAEV_FAILURE),
        _run(60, _assessment("prioritization", "good")),
    ]
    out = await _get(stage_world, "prioritization", rows)
    assert out["assessment"]["score_read"] == "fair"
    assert out["refresh_failed"] is None


async def test_an_unknown_score_without_auth_failure_replaces_it(stage_world: SimpleNamespace) -> None:
    rows = [_run(5, _assessment("prioritization", "unknown")), _run(60, _assessment("prioritization", "good"))]
    out = await _get(stage_world, "prioritization", rows)
    assert out["assessment"]["score_read"] == "unknown"
    assert out["refresh_failed"] is None


async def test_with_no_earlier_assessment_the_degraded_one_is_shown(stage_world: SimpleNamespace) -> None:
    rows = [_run(5, _assessment("prioritization", "unknown"), _OAEV_FAILURE)]
    out = await _get(stage_world, "prioritization", rows)
    assert out["status"] == "ready"
    assert out["assessment"]["score_read"] == "unknown"
    assert out["refresh_failed"] is None


async def test_an_older_degraded_run_is_not_a_refresh_failure(stage_world: SimpleNamespace) -> None:
    rows = [
        _run(5, _assessment("prioritization", "good")),
        _run(60, _assessment("prioritization", "unknown"), _OAEV_FAILURE),
    ]
    out = await _get(stage_world, "prioritization", rows)
    assert out["assessment"]["score_read"] == "good"
    assert out["refresh_failed"] is None
