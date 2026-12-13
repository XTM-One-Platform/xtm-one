# SPDX-License-Identifier: Apache-2.0
"""#5302: a validation card never recommends the whole fleet while the scenario healthcheck reports an error.

Pinned without a database and without OpenAEV:
- a broad card whose healthcheck is in ERROR recommends the sample and leads with the unscored warning;
- a broad card whose healthcheck is OK (or WARNING only) keeps the default recommended, unchanged;
- with no sample option, the recommendation moves onto an option that runs nothing, never the cleanup;
- a recommendation already off the whole scope stays; the completion is idempotent;
- the gate write reads the healthcheck as the item's user and never fails on an unreadable answer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_validation_healthcheck as healthcheck
from app.services import ctem_validation_scenario as scenario_mod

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


def test_a_broad_card_with_a_healthcheck_error_recommends_the_sample_and_warns() -> None:
    out = healthcheck.apply_errors(_BROAD, healthcheck.failing_types(_ERROR_ROWS))
    assert out["recommendation"] == "B"
    context = str(out["context"])
    assert context.startswith(healthcheck.HEALTHCHECK_LEAD)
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


def test_without_a_sample_the_recommendation_runs_nothing_and_never_cleans_up() -> None:
    ask = {
        "question": "Q?",
        "context": "c",
        "options": [
            {"key": "A", "label": "Launch on every in-scope endpoint", "effect": "Runs on the whole group."},
            {"key": "B", "label": "Reject and clean up", "effect": "Deletes the scenario."},
            {"key": "C", "label": "Validate manually", "effect": "A person tests the threat outside this scenario."},
        ],
        "recommendation": "A",
    }
    out = healthcheck.apply_errors(ask, ["agent_or_executor"])
    assert out["recommendation"] == "C"
    assert "agent or executor check failed" in str(out["context"])


def test_a_recommendation_off_the_whole_scope_stays() -> None:
    ask = {**_BROAD, "recommendation": "B"}
    assert healthcheck.apply_errors(ask, ["security_system_collector"])["recommendation"] == "B"
    bounded = {
        **_BROAD,
        "options": [{"key": "A", "label": "Launch on the case's own assets", "effect": "Runs on 4 assets."}],
        "recommendation": "A",
    }
    assert healthcheck.apply_errors(bounded, ["security_system_collector"])["recommendation"] == "A"


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _scenario_event() -> SimpleNamespace:
    return SimpleNamespace(
        kind="scenario",
        at=_NOW - timedelta(hours=1),
        from_value="2/2",
        to_value=_SCENARIO_ID,
        reason="Desktop client exploitation",
        evidence=f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
    )


async def _gate(monkeypatch: pytest.MonkeyPatch, answer: Any, user_id: object = "u-1") -> Any:
    from app.services import ctem_cases_store as store

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)
    read: list[tuple[object, object]] = []

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: [_scenario_event()]}

    async def _errors(_db: Any, user: object, scenario_id: object) -> list[str]:
        read.append((user, scenario_id))
        if isinstance(answer, Exception):
            raise answer
        return healthcheck.failing_types(answer) if user else []

    monkeypatch.setattr(store, "events_of", _events_of)
    monkeypatch.setattr(healthcheck, "scenario_errors", _errors)
    out = await scenario_mod.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _BROAD,
        user_id=user_id,
    )
    return out, read


async def test_the_gate_write_reads_the_healthcheck_as_the_item_user(monkeypatch: pytest.MonkeyPatch) -> None:
    out, read = await _gate(monkeypatch, _ERROR_ROWS)
    assert read == [("u-1", _SCENARIO_ID)]
    assert out["recommendation"] == "B"
    assert str(out["context"]).startswith(healthcheck.HEALTHCHECK_LEAD)


async def test_the_gate_write_keeps_the_default_on_a_healthy_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    out, _ = await _gate(monkeypatch, [{"type": "smtp", "status": "WARNING"}])
    assert out["recommendation"] == "A"
    assert not str(out["context"]).startswith(healthcheck.HEALTHCHECK_LEAD)


async def test_scenario_errors_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_metrics_collector

    assert await healthcheck.scenario_errors(None, None, _SCENARIO_ID) == []  # type: ignore[arg-type]

    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("OpenAEV gone")

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _boom)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) == []  # type: ignore[arg-type]

    async def _no_access(*_a: Any, **_k: Any) -> Any:
        return None

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _no_access)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) == []  # type: ignore[arg-type]


async def test_scenario_errors_reads_the_scenario_healthchecks(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common
    from app.services import ctem_metrics_collector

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

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _creds)
    monkeypatch.setattr(_common, "_api", _api)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) == ["security_system_collector"]  # type: ignore[arg-type]
