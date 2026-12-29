# SPDX-License-Identifier: Apache-2.0
"""#5984: a viewer's case list never serves a days-old stale view, and the briefing never states it as current.

A non-admin viewer whose background view build kept failing (OpenAEV refusing the identity) was
served the same previous view for 58.7 hours, marked only ``view.stale``; the exposure briefing
then wrote its case figures as current (16 devices where an administrator read 26).

Acceptance tests of the issue:
1. a viewer with a previous view older than the serve bound and a background build that raises
   gets a fresh view or a partial answer, never ``stale: true`` with an age above the bound; the
   failure is logged at WARNING with the viewer and the cause;
2. the briefing contract, fed ``view.stale`` true and ``age_seconds`` 211182, lists the case
   source as unread with its age and never states the case counts as current.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from jsonschema import validate

from app.agents import builtin_agents
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as view_of


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = str(value)
        return True

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)

    async def incr(self, key: str) -> int:
        self.data[key] = str(int(self.data.get(key) or 0) + 1)
        return int(self.data[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.data


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    client = FakeRedis()

    async def _redis() -> FakeRedis:
        return client

    async def no_signals(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    async def no_details(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    @contextlib.asynccontextmanager
    async def session() -> Any:
        yield None

    monkeypatch.setattr(view_generation, "redis", _redis)
    monkeypatch.setattr(view_of, "signal_members", no_signals)
    monkeypatch.setattr(view_of, "source_signal_members", no_signals)
    monkeypatch.setattr(view_of, "signal_details", no_details)
    monkeypatch.setattr("app.core.database.async_session", session)
    view_of._decoded.clear()
    return client


def _issue() -> SourceIssue:
    return SourceIssue(source="opencti", external_id="a", name="CVE-1")


def _keep_previous(redis: FakeRedis, user: str, age_seconds: int) -> None:
    """The viewer's previous view, built *age_seconds* ago, kept as a list read finds it."""
    old = view_of.ViewerView(
        issues={"opencti:a": _issue()},
        judged={"opencti:a"},
        built_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )
    redis.data[view_of._previous_key(user, "cyber")] = old.to_json()
    redis.data[view_of._latest_key(user, "cyber")] = "0"


@pytest.mark.asyncio
async def test_an_over_bound_view_with_a_failing_build_answers_partial_and_warns(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(db: Any, user_id: str, vertical: str) -> view_of.ViewerView:
        raise RuntimeError("openaev rejected the token (403)")

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", failing)
    monkeypatch.setattr(view_of, "LIST_BUILD_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(view_of, "LIST_POLL_SECONDS", 0.01)
    _keep_previous(redis, "u-5984", 211182)
    with caplog.at_level(logging.WARNING, logger=view_of.logger.name):
        view = await view_of.viewer_view(None, "u-5984", "cyber", stale_ok=True)
    condition = view.condition()
    # Never the 58 h old figures marked stale: a partial answer where nothing is judged.
    assert not view.stale and not view.sees("opencti:a") and not view.judges("opencti:a")
    assert condition["complete"] is False and condition["stale"] is False
    assert condition["partial_reason"] == "expired" and condition["unserved_age_seconds"] >= 211182
    assert condition["reason"] == "rebuild_failing"
    assert condition["rebuild_failing"]["failures"] == 1
    assert "openaev rejected the token" in condition["rebuild_failing"]["cause"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("u-5984" in r.getMessage() and "openaev rejected the token" in r.getMessage() for r in warnings)


@pytest.mark.asyncio
async def test_an_over_bound_view_whose_build_lands_in_the_wait_answers_the_fresh_view(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read_view(db: Any, user_id: str, vertical: str) -> view_of.ViewerView:
        return view_of.ViewerView(issues={"opencti:a": _issue()}, judged={"opencti:a"}, built_at=datetime.now(UTC))

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", read_view)
    monkeypatch.setattr(view_of, "LIST_POLL_SECONDS", 0.01)
    redis.data[view_of._build_failures_key("u-fresh", "cyber")] = '{"failures": 2, "cause": "x", "since": "s"}'
    _keep_previous(redis, "u-fresh", view_of.STALE_VIEW_SERVE_SECONDS + 600)
    view = await view_of.viewer_view(None, "u-fresh", "cyber", stale_ok=True)
    condition = view.condition()
    assert view.sees("opencti:a") and not view.stale and "partial_reason" not in condition
    assert condition["age_seconds"] is not None and condition["age_seconds"] <= view_of.STALE_VIEW_SERVE_SECONDS
    # The build that landed clears the failure record.
    assert view_of._build_failures_key("u-fresh", "cyber") not in redis.data


@pytest.mark.asyncio
async def test_a_previous_view_within_the_bound_still_answers_stale_and_names_failing_builds(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(view_of, "_revalidate", lambda u, v, g, **_kw: started.append(u))
    redis.data[view_of._build_failures_key("u-near", "cyber")] = '{"failures": 3, "cause": "boom", "since": "s"}'
    _keep_previous(redis, "u-near", 600)
    view = await view_of.viewer_view(None, "u-near", "cyber", stale_ok=True)
    condition = view.condition()
    assert view.stale and view.sees("opencti:a") and started == ["u-near"]
    assert condition["age_seconds"] <= view_of.STALE_VIEW_SERVE_SECONDS
    assert condition["reason"] == "rebuild_failing" and condition["rebuild_failing"]["failures"] == 3


def test_the_serve_bound_is_the_documented_hour_and_no_more_than_the_kept_view() -> None:
    assert view_of.STALE_VIEW_SERVE_SECONDS == 3600
    assert view_of.STALE_VIEW_SERVE_SECONDS < view_of.STALE_VIEW_TTL_SECONDS


def test_a_rejected_product_is_explained_in_the_view_condition() -> None:
    view = view_of.ViewerView(missing=["openaev"], reasons={"openaev": "rejected"})
    meaning = view.condition()["products_missing_meaning"]["openaev"]
    assert "refused this viewer's identity" in meaning


def test_the_briefing_contract_marks_a_stale_case_view_unread_with_its_age() -> None:
    persona = " ".join(builtin_agents._EXPOSURE_BRIEFING_PERSONA.split())
    prompt = " ".join(builtin_agents._EXPOSURE_BRIEFING_PROMPT.split())
    for text in (persona, prompt):
        assert "`scope.view.stale`" in text and "`age_seconds`" in text
        assert "`coverage.unread`" in text and "get_ctem_case" in text
        assert "Never present a stale or partial case count as current" in text
        assert "refused this user's identity" in text
    # The briefing fed view.stale true, age_seconds 211182 (58.7 h) records the case source unread.
    briefing = {
        "headline": "Patch case exposure, figures 58 hours old",
        "summary": "One patch case leads. The CTEM case view was 58 hours old.",
        "posture_trend": "stable",
        "coverage": {
            "opencti": True,
            "openaev": False,
            "unread": [{"product": "ctem_cases", "source": "CTEM cases", "reason": "case view 58 hours old"}],
        },
        "key_findings": [{"title": "Patch case", "severity": "high", "source": "ctem_case"}],
        "recommended_focus": "Patch the devices of the case.",
    }
    validate(briefing, builtin_agents._EXPOSURE_BRIEFING_SCHEMA)
