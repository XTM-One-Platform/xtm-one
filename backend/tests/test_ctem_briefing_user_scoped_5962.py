# SPDX-License-Identifier: Apache-2.0
"""#5962: a per-user exposure briefing never states a user-scoped empty OpenAEV
read as an organization-wide zero, and a 401 / 403 in the run makes the
product partially covered.

Acceptance test of the issue: the OpenAEV scenario and exercise searches answer
empty and the channel list answers 403 in a per-user briefing run. The tool
answers say the scope, the briefing contract tells the model to write zeros as
user-scoped, and the parsed briefing lists OpenAEV in ``coverage.unread`` and
``coverage.partial`` even when the model left it out.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import builtin_agents
from app.api.v1 import ctem_metrics
from app.integrations.providers.openaev import _common, build_tools
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "https://demo.openaev.io"
NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)

_CHANNEL_403 = {
    "integration": "openaev",
    "status": "403",
    "first_tool": "manage_openaev_channel",
    "tools": ["manage_openaev_channel"],
    "readable": True,
}


class _Resp:
    status_code = 200
    content = b"{}"
    text = "{}"
    headers: dict[str, str] = {}

    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


async def _empty_transport(
    client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any
) -> tuple[_Resp, None]:
    if url == f"{BASE}/api/settings":
        return _Resp({}), None
    return _Resp({"content": [], "totalElements": 0}), None


async def _call(monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(_common, "safe_request", _empty_transport)
    executor = CallableToolExecutor()
    build_tools(f"{BASE}||test-token", executor)
    result = await executor.execute_tool(ToolCall(id=f"call-{name}", name=name, arguments=arguments))
    return result.content


async def test_an_empty_scenario_search_says_it_is_scoped_to_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _call(monkeypatch, "search_openaev_scenarios", {})
    assert "No scenarios visible to this account" in content
    assert "No scenarios found" not in content


async def test_an_empty_exercise_search_says_it_is_scoped_to_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _call(monkeypatch, "search_openaev_exercises", {})
    assert "No exercises visible to this account" in content
    assert "No exercises found" not in content


def test_the_briefing_contract_words_zeros_as_user_scoped() -> None:
    persona = " ".join(builtin_agents._EXPOSURE_BRIEFING_PERSONA.split())
    prompt = " ".join(builtin_agents._EXPOSURE_BRIEFING_PROMPT.split())
    for text in (persona, prompt):
        assert "no scenarios visible to you" in text
        assert "never an organization count" in text
        assert "Every 401 or 403 goes to `coverage.unread`." in text


def _briefing(coverage: dict[str, Any]) -> dict[str, Any]:
    return {
        "vertical": "cyber",
        "headline": "h",
        "summary": "s",
        "posture_trend": "stable",
        "coverage": coverage,
    }


def _run(summary: dict[str, Any], failures: list[dict[str, Any]] | None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        created_at=NOW - timedelta(minutes=5),
        result_summary=json.dumps(summary),
        status="completed",
        stop_reason=None,
        integration_auth_failures=failures,
    )


def test_a_403_the_model_omitted_marks_openaev_partial() -> None:
    parsed = _briefing({"opencti": True, "openaev": True})
    out = ctem_metrics._apply_auth_coverage(_run(parsed, [_CHANNEL_403]), parsed)
    unread = out["coverage"]["unread"]
    assert [u["product"] for u in unread] == ["openaev"]
    assert unread[0]["source"] == "manage_openaev_channel"
    assert "not allowed" in unread[0]["reason"]
    assert out["coverage"]["partial"] == ["openaev"]


def test_an_unread_entry_the_model_wrote_is_kept_and_not_duplicated() -> None:
    mine = {"product": "openaev", "source": "channels", "reason": "403"}
    parsed = _briefing({"opencti": True, "openaev": True, "unread": [mine]})
    out = ctem_metrics._apply_auth_coverage(_run(parsed, [_CHANNEL_403]), parsed)
    assert out["coverage"]["unread"] == [mine]
    assert out["coverage"]["partial"] == ["openaev"]


def test_a_run_without_auth_failures_is_unchanged() -> None:
    parsed = _briefing({"opencti": True, "openaev": True})
    out = ctem_metrics._apply_auth_coverage(_run(parsed, None), parsed)
    assert "unread" not in out["coverage"]
    assert "partial" not in out["coverage"]


def test_a_stage_assessment_without_coverage_is_unchanged() -> None:
    parsed = {"stage": "validation", "vertical": "cyber", "score_read": "good"}
    assert ctem_metrics._apply_auth_coverage(_run(parsed, [_CHANNEL_403]), parsed) == parsed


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


async def test_the_briefing_read_serves_openaev_as_partial() -> None:
    run = _run(_briefing({"opencti": True, "openaev": True}), [_CHANNEL_403])
    db = cast(Any, _Db([run]))
    found = await ctem_metrics._recent_vertical_artifacts(db, uuid.uuid4(), uuid.uuid4(), "cyber")
    assert found
    _run_row, parsed = found[0]
    assert parsed["coverage"]["partial"] == ["openaev"]
    assert parsed["coverage"]["unread"][0]["product"] == "openaev"
