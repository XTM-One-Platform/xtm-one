# SPDX-License-Identifier: Apache-2.0
"""#5302, #7190: a validation card says a scenario healthcheck error and keeps the agent's recommendation.

Pinned without a database and without OpenAEV:
- a broad card whose healthcheck is in ERROR leads with the unscored warning, keeps its recommendation, and
  the filing agent gets a write warning naming the check;
- a broad card whose healthcheck is OK (or WARNING only) is unchanged;
- the completion is idempotent;
- the gate write reads the healthcheck as the item's user and never fails on an unreadable answer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_validation_healthcheck as healthcheck
from app.services.ctem.validation import scenario_ask
from app.services import ctem_validation_scenario as scenario_mod
from app.services.ctem.core import card_leads

_NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"

_BROAD: dict[str, Any] = {
    "question": "Launch the validation of the threat?",
    "context": "The scenario targets 85 workstations.",
    "options": [
        {"key": "A", "label": "Launch on the default scope", "effect": "Runs on the 85 assets of All Windows."},
        {"key": "B", "label": "Launch on the sample", "effect": "Runs on 3 assets: the Windows sample group."},
        {"key": "C", "label": "Custom assets", "effect": "Runs on the assets you name."},
        {"key": "D", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}

_ERROR_ROWS = [
    {"type": "security_system_collector", "detail": "SERVICE_UNAVAILABLE", "status": "ERROR"},
    {"type": "smtp", "detail": "SERVICE_UNAVAILABLE", "status": "WARNING"},
]


def test_failing_types_keeps_errors_once_in_order() -> None:
    rows = [*_ERROR_ROWS, {"type": "security_system_collector", "status": "ERROR"}, "junk"]
    assert healthcheck.failing_types(rows) == ["security_system_collector"]
    assert healthcheck.failing_types([{"type": "smtp", "status": "WARNING"}]) == []
    assert healthcheck.failing_types(None) == []


def test_a_broad_card_with_a_healthcheck_error_keeps_the_recommendation_and_warns() -> None:
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_BROAD, healthcheck.failing_types(_ERROR_ROWS))
    assert out["recommendation"] == "A"
    (warning,) = healthcheck.take_warnings()
    assert "option A" in warning and "security system collector" in warning
    context = str(out["context"])
    assert card_leads.HEALTHCHECK_LEAD in context
    assert "security system collector check failed" in context
    assert "unscored" in context
    # The agent's own context follows the platform line, and every option stays.
    assert "85 workstations" in context
    assert [o["key"] for o in out["options"]] == ["A", "B", "C", "D"]
    # Idempotent: a second completion of the same card is the same card.
    assert healthcheck.apply_errors(out, ["security_system_collector"]) == out


def test_a_broad_card_with_a_healthy_scenario_keeps_the_default() -> None:
    assert healthcheck.apply_errors(_BROAD, []) == _BROAD
    warning_only = healthcheck.failing_types([{"type": "smtp", "status": "WARNING"}])
    assert healthcheck.apply_errors(_BROAD, warning_only)["recommendation"] == "A"


def test_a_recommendation_is_never_changed_whatever_the_options() -> None:
    ask = {
        "question": "Q?",
        "context": "c",
        "options": [
            {"key": "A", "label": "Launch on every in-scope endpoint", "effect": "Runs on the whole group."},
            {"key": "B", "label": "Reject and clean up", "effect": "Deletes the scenario."},
            {"key": "C", "label": "Validate manually", "effect": "A person tests the threat outside this scenario."},
        ],
    }
    for key in ("A", "B", "C"):
        out = healthcheck.apply_errors({**ask, "recommendation": key}, ["agent_or_executor"])
        assert out["recommendation"] == key
        assert "agent or executor check failed" in str(out["context"])


def test_only_a_recommended_run_is_warned_about() -> None:
    healthcheck.take_warnings()
    healthcheck.apply_errors({**_BROAD, "recommendation": "D"}, ["security_system_collector"])
    healthcheck.apply_errors(_BROAD, [])
    assert healthcheck.take_warnings() == []
    healthcheck.apply_errors({**_BROAD, "recommendation": "B"}, ["security_system_collector"])
    assert healthcheck.take_warnings() == [healthcheck.run_warning("B", ["security_system_collector"])]


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _scenario_event(figures: str = "2/2") -> SimpleNamespace:
    return SimpleNamespace(
        kind="scenario",
        at=_NOW - timedelta(hours=1),
        from_value=figures,
        to_value=_SCENARIO_ID,
        reason="Desktop client exploitation",
        evidence=f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
    )


async def _gate(
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
    user_id: object = "u-1",
    *,
    figures: str = "2/2",
    ask: Any = None,
) -> Any:
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)
    read: list[tuple[object, object]] = []

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: [_scenario_event(figures)]}

    async def _errors(_db: Any, user: object, scenario_id: object) -> list[str]:
        read.append((user, scenario_id))
        if isinstance(answer, Exception):
            raise answer
        return healthcheck.failing_types(answer) if user else []

    monkeypatch.setattr(case_history, "events_of", _events_of)
    monkeypatch.setattr(healthcheck, "scenario_errors", _errors)
    out = await scenario_ask.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _BROAD if ask is None else ask,
        user_id=user_id,
    )
    return out, read


async def test_the_gate_write_reads_the_healthcheck_as_the_item_user(monkeypatch: pytest.MonkeyPatch) -> None:
    out, read = await _gate(monkeypatch, _ERROR_ROWS)
    assert read == [("u-1", _SCENARIO_ID)]
    assert out["recommendation"] == "A"
    assert card_leads.HEALTHCHECK_LEAD in str(out["context"])


async def test_the_gate_write_keeps_the_default_on_a_healthy_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    out, _ = await _gate(monkeypatch, [{"type": "smtp", "status": "WARNING"}])
    assert out["recommendation"] == "A"
    assert card_leads.HEALTHCHECK_LEAD not in str(out["context"])


@pytest.mark.parametrize("figures", ["0/2", "1/2", "2/2"])
async def test_a_re_completed_card_is_unchanged_whatever_its_platform_lines(
    monkeypatch: pytest.MonkeyPatch, figures: str
) -> None:
    # Review of #5305: the healthcheck line in front of a not-playable or partial line made every
    # completion add both lines again.
    once, _ = await _gate(monkeypatch, _ERROR_ROWS, figures=figures)
    twice, _ = await _gate(monkeypatch, _ERROR_ROWS, figures=figures, ask=once)
    thrice, _ = await _gate(monkeypatch, _ERROR_ROWS, figures=figures, ask=twice)
    assert twice["context"] == once["context"]
    assert thrice == twice
    full = str(twice.get("context_full") or twice["context"])
    assert full.count(card_leads.HEALTHCHECK_LEAD) == 1
    assert full.count(card_leads.NOT_PLAYABLE_LEAD) <= 1
    assert full.count(card_leads.PARTIAL_LEAD) <= 1


@pytest.mark.parametrize("figures", ["1/2", "2/2"])
async def test_a_recovered_healthcheck_drops_its_line(monkeypatch: pytest.MonkeyPatch, figures: str) -> None:
    errored, _ = await _gate(monkeypatch, _ERROR_ROWS, figures=figures)
    recovered, _ = await _gate(monkeypatch, [{"type": "smtp", "status": "OK"}], figures=figures, ask=errored)
    full = str(recovered.get("context_full") or recovered["context"])
    assert card_leads.HEALTHCHECK_LEAD not in full
    assert "85 workstations" in full


async def test_scenario_errors_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    # #5507: a healthcheck that cannot be read is None (unread), never [] (healthy).
    from app.services.ctem.core import product_credentials

    assert await healthcheck.scenario_errors(None, None, _SCENARIO_ID) is None  # type: ignore[arg-type]

    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("OpenAEV gone")

    monkeypatch.setattr(product_credentials, "user_creds", _boom)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) is None  # type: ignore[arg-type]

    async def _no_access(*_a: Any, **_k: Any) -> Any:
        return None

    monkeypatch.setattr(product_credentials, "user_creds", _no_access)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) is None  # type: ignore[arg-type]


async def test_scenario_errors_reads_the_scenario_healthchecks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common
    from app.services.ctem.core import product_credentials

    async def _creds(_db: Any, user_id: str, provider: str, *, release: bool = True) -> Any:
        assert (user_id, provider, release) == ("u-1", "openaev", False)
        return "https://aev.example.com", {"Authorization": "Bearer t"}

    class _Resp:
        content = b"[]"

        def json(self) -> Any:
            return _ERROR_ROWS

    async def _api(base_url: str, headers: Any, method: str, path: str, action: str, **_kw: Any) -> Any:
        assert (method, path) == ("get", f"/api/scenarios/{_SCENARIO_ID}/healthchecks")
        return _Resp(), None

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(_common, "_api", _api)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) == ["security_system_collector"]  # type: ignore[arg-type]
