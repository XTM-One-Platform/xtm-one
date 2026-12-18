# SPDX-License-Identifier: Apache-2.0
"""#5552: a healthcheck the filing agent read leads the validation card when the platform's own read fails.

Pinned without a database and without OpenAEV:
- platform read fails, the agent recorded a healthcheck in ERROR: the error line leads, no unread line,
  the recommendation moves to the sample and the card says so;
- platform read fails, the recorded healthcheck has only WARNING: the warnings are listed, no unread line,
  the recommendation stays;
- platform read fails, nothing recorded (or a stale record): the unread line says why, the recommendation moves;
- a re-completion with a fresh recorded healthcheck replaces a previous unread line;
- the platform's read is scoped to the OpenAEV tenant the agent's tools use;
- the seeded re-test prompts read the healthcheck before filing the gate.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_validation_healthcheck as healthcheck
from app.services import ctem_validation_scenario as scenario_mod

_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_ASK: dict[str, Any] = {
    "question": "Launch the re-test?",
    "context": "The scenario targets 85 workstations.",
    "options": [
        {"key": "A", "label": "Launch on the default scope", "effect": "Runs on the 85 assets of All Windows."},
        {"key": "B", "label": "Launch on the sample", "effect": "Runs on 3 assets: the Windows sample group."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}
_ERROR_ROWS = [{"type": "security_system_collector", "detail": "EMPTY", "status": "ERROR"}]
_WARN_ROWS = [
    {"type": "agent_or_executor", "detail": "INACTIVE", "status": "WARNING"},
    {"type": "smtp", "status": "OK"},
]


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


async def _gate(
    monkeypatch: pytest.MonkeyPatch, payload: Any, *, ask: Any = None, platform: list[str] | None = None
) -> Any:
    from app.services import ctem_cases_store as store

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        event = SimpleNamespace(
            kind="scenario",
            at=_NOW - timedelta(hours=1),
            from_value="2/2",
            to_value=_SCENARIO_ID,
            reason="Desktop client exploitation",
            evidence=f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
        )
        return {ids[0]: [event]}

    async def _errors(_db: Any, _user: object, _scenario_id: object) -> list[str] | None:
        if platform is None:
            healthcheck._unread(_scenario_id, "HTTP error: HTTP 404 scenario healthchecks")
        return platform

    monkeypatch.setattr(store, "events_of", _events_of)
    monkeypatch.setattr(healthcheck, "scenario_errors", _errors)
    return await scenario_mod.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _ASK if ask is None else ask,
        payload=payload,
        user_id="u-1",
    )


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


def _fresh(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"healthcheck": {"read_at": datetime.now(UTC).isoformat(), "rows": rows}}


async def test_a_recorded_error_leads_and_moves_the_recommendation(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate(monkeypatch, _fresh(_ERROR_ROWS))
    full = _full(out)
    assert str(out["context"]).startswith(healthcheck.HEALTHCHECK_LEAD)
    assert "security system collector" in full
    assert healthcheck.UNREAD_LEAD not in full
    assert out["recommendation"] == "B"
    assert f"{healthcheck.MOVED_LEAD} from A to B" in full


async def test_recorded_warnings_are_listed_and_keep_the_recommendation(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate(monkeypatch, _fresh(_WARN_ROWS))
    full = _full(out)
    assert str(out["context"]).startswith(healthcheck.WARNING_LEAD)
    assert "agent or executor" in full
    assert "mail sending" not in full
    assert healthcheck.UNREAD_LEAD not in full
    assert healthcheck.MOVED_LEAD not in full
    assert out["recommendation"] == "A"


async def test_a_recorded_ok_healthcheck_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate(monkeypatch, {"healthcheck": [{"type": "smtp", "status": "OK"}]})
    full = _full(out)
    assert not any(
        lead in full for lead in (healthcheck.UNREAD_LEAD, healthcheck.WARNING_LEAD, healthcheck.HEALTHCHECK_LEAD)
    )
    assert out["recommendation"] == "A"


@pytest.mark.parametrize("payload", [None, {"healthcheck": {"read_at": "2026-01-01T00:00:00Z", "rows": _ERROR_ROWS}}])
async def test_nothing_recorded_keeps_the_unread_line_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    out = await _gate(monkeypatch, payload)
    full = _full(out)
    assert str(out["context"]).startswith(healthcheck.UNREAD_LINE)
    assert "The platform could not read it: HTTP error: HTTP 404 scenario healthchecks." in full
    assert out["recommendation"] == "B"
    assert f"{healthcheck.MOVED_LEAD} from A to B" in full


async def test_a_fresh_recorded_healthcheck_replaces_a_previous_unread_line(monkeypatch: pytest.MonkeyPatch) -> None:
    unread = await _gate(monkeypatch, None)
    again = await _gate(monkeypatch, None, ask=unread)
    assert again == unread
    assert _full(again).count(healthcheck.MOVED_LEAD) == 1
    # The update carries a fresh healthcheck in WARNING: the unread and move lines go, the card reads as the agent read.
    recovered = await _gate(monkeypatch, _fresh(_WARN_ROWS), ask={**again, "recommendation": "A"})
    full = _full(recovered)
    assert healthcheck.UNREAD_LEAD not in full
    assert healthcheck.MOVED_LEAD not in full
    assert full.startswith(healthcheck.WARNING_LEAD)
    assert "85 workstations" in full


async def test_the_platform_read_wins_over_a_record(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate(monkeypatch, _fresh(_ERROR_ROWS), platform=[])
    assert out["recommendation"] == "A"
    assert healthcheck.HEALTHCHECK_LEAD not in _full(out)


def test_recorded_healthcheck_shapes() -> None:
    now = datetime.now(UTC)
    assert healthcheck.recorded_healthcheck(None) is None
    assert healthcheck.recorded_healthcheck({}) is None
    assert healthcheck.recorded_healthcheck({"healthcheck": "fine"}) is None
    assert healthcheck.recorded_healthcheck({"healthcheck": _ERROR_ROWS}) == (["security_system_collector"], [])
    assert healthcheck.recorded_healthcheck({"healthcheck": {"checks": _WARN_ROWS}}) == ([], ["agent_or_executor"])
    stale = {"healthcheck": {"read_at": (now - timedelta(days=2)).isoformat(), "rows": _ERROR_ROWS}}
    assert healthcheck.recorded_healthcheck(stale, now=now) is None


async def test_scenario_errors_reads_on_the_tools_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.http import RefreshableHeaders
    from app.integrations.providers.openaev import _common
    from app.services import ctem_metrics_collector

    headers = RefreshableHeaders({"Authorization": "Bearer t"})
    paths: list[str] = []

    async def _creds(*_a: Any, **_k: Any) -> Any:
        return "https://aev.example.com", headers

    async def _tenant(_db: Any, _user: str) -> str:
        return "tenant-7"

    class _Resp:
        content = b"[]"

        def json(self) -> Any:
            return _ERROR_ROWS

    async def _send(base_url: str, hdrs: Any, method: str, path: str, action: str, **_kw: Any) -> Any:
        scoped, _ = await _common._scope_path(hdrs, path)
        paths.append(scoped)
        return _Resp(), None

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _creds)
    monkeypatch.setattr(healthcheck, "_configured_tenant", _tenant)
    monkeypatch.setattr(_common, "_api", _send)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) == ["security_system_collector"]  # type: ignore[arg-type]
    assert paths == [f"/api/tenants/tenant-7/scenarios/{_SCENARIO_ID}/healthchecks"]
    assert healthcheck.last_unread_reason() == ""


async def test_an_unread_reason_is_kept_for_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_metrics_collector

    async def _none(*_a: Any, **_k: Any) -> Any:
        return None

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _none)
    assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) is None  # type: ignore[arg-type]
    assert healthcheck.last_unread_reason() == "no OpenAEV credentials for the item's user"


def test_the_retest_prompts_read_the_healthcheck_before_filing() -> None:
    from app.agents import builtin_agents

    assert "manage_openaev_scenario (action healthcheck)" in builtin_agents.CTEM_RETEST_GATE_BLOCK_RULE
    assert "healthcheck {read_at" in builtin_agents.CTEM_RETEST_GATE_BLOCK_RULE
