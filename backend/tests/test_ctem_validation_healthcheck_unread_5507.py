# SPDX-License-Identifier: Apache-2.0
"""#5507: an unread scenario healthcheck is said on the validation card, and the agent's question survives.

Pinned without a database and without OpenAEV:
- a partial scenario whose healthcheck is in ERROR leads with the error line, asks the stock partial question,
  keeps the agent's question in the full context and the agent's recommendation (#7190);
- a healthcheck that cannot be read (no credentials, HTTP 500, empty body, exception) is ``None``, logs a
  warning naming the path, and the card leads with the unread line and the recorded precondition;
- an agent context over 800 characters keeps the sentence that names the empty collector;
- a re-completed card is unchanged, and a recovered healthcheck removes the unread line.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.core import card_leads
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as scenario_mod

_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_AGENT_QUESTION = "No security collector is linked to the scenario: launch on the sample anyway?"
_COLLECTOR = "The security system collector of the scenario is empty in OpenAEV."

_ASK: dict[str, Any] = {
    "question": _AGENT_QUESTION,
    "context": "The scenario targets 85 workstations.",
    "options": [
        {"key": "A", "label": "Launch on the default scope", "effect": "Runs on the 85 assets of All Windows."},
        {"key": "B", "label": "Launch on the sample", "effect": "Runs on 3 assets: the Windows sample group."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}
_ERROR_ROWS = [{"type": "security_system_collector", "detail": "EMPTY", "status": "ERROR"}]
_PAYLOAD = {"gate": "ctem.validation.non_readonly", "precondition": "SECURITY_SYSTEM_COLLECTOR EMPTY / ERROR"}


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _scenario_event(figures: str) -> SimpleNamespace:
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
    *,
    figures: str = "1/2",
    ask: Any = None,
    payload: Any = None,
) -> Any:
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: [_scenario_event(figures)]}

    async def _errors(_db: Any, _user: object, _scenario_id: object) -> list[str] | None:
        return None if answer is None else healthcheck.failing_types(answer)

    monkeypatch.setattr(case_history, "events_of", _events_of)
    monkeypatch.setattr(healthcheck, "scenario_errors", _errors)
    return await scenario_ask.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _ASK if ask is None else ask,
        payload=payload,
        user_id="u-1",
    )


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


async def test_a_partial_scenario_with_a_collector_error_keeps_the_agent_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _gate(monkeypatch, _ERROR_ROWS)
    assert card_leads.HEALTHCHECK_LEAD in str(out["context"])
    assert out["question"] == scenario_mod.PARTIAL_QUESTION
    assert _AGENT_QUESTION in _full(out)
    assert out["recommendation"] == "A"


async def test_an_unread_healthcheck_leads_with_the_unread_line_and_the_precondition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _gate(monkeypatch, None, payload=_PAYLOAD)
    context = str(out["context"])
    assert healthcheck.UNREAD_LINE in context
    assert f"{card_leads.PRECONDITION_LEAD} SECURITY_SYSTEM_COLLECTOR EMPTY / ERROR" in context
    assert out["recommendation"] == "A"
    # Unread is never healthy: without a precondition the line still leads.
    bare = await _gate(monkeypatch, None, figures="2/2")
    assert healthcheck.UNREAD_LINE in str(bare["context"])
    assert bare["recommendation"] == "A"


def _resp(content: bytes) -> Any:
    class _Resp:
        def json(self) -> Any:
            return _ERROR_ROWS

    resp = _Resp()
    resp.content = content  # type: ignore[attr-defined]
    return resp


@pytest.mark.parametrize(
    ("creds", "api", "why"),
    [
        ("none", None, "no OpenAEV credentials"),
        ("ok", (None, "HTTP 500"), "HTTP error"),
        ("ok", ("empty", None), "empty answer"),
        ("boom", None, "exception"),
    ],
)
async def test_every_unread_path_is_none_and_logs_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, creds: str, api: Any, why: str
) -> None:
    from app.integrations.providers.openaev import _common
    from app.services.ctem.core import product_credentials

    async def _creds(*_a: Any, **_k: Any) -> Any:
        if creds == "boom":
            raise RuntimeError("OpenAEV gone")
        return None if creds == "none" else ("https://aev.example.com", {"Authorization": "Bearer t"})

    async def _api(*_a: Any, **_k: Any) -> Any:
        body, err = api
        return (_resp(b"") if body == "empty" else None), err

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(_common, "_api", _api)
    with caplog.at_level(logging.WARNING, logger=healthcheck.__name__):
        assert await healthcheck.scenario_errors(None, "u-1", _SCENARIO_ID) is None  # type: ignore[arg-type]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("not read" in m and why in m for m in warnings), warnings


async def test_a_long_context_keeps_the_collector_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    filler = " ".join(f"Endpoint group {name} was reviewed by the team last quarter." for name in "abcdefghijklmnop")
    filler = filler.replace("0", "").replace("1", "")
    long_context = f"{filler} {_COLLECTOR} The run should wait for the owner."
    assert len(long_context) > 800
    out = await _gate(monkeypatch, _ERROR_ROWS, ask={**_ASK, "context": long_context})
    assert _COLLECTOR in str(out["context"])
    assert len(str(out["context"])) <= scenario_mod._MAX_CONTEXT_CHARS


@pytest.mark.parametrize("figures", ["0/2", "1/2", "2/2"])
async def test_an_unread_card_is_idempotent_and_drops_its_lines_once_read(
    monkeypatch: pytest.MonkeyPatch, figures: str
) -> None:
    once = await _gate(monkeypatch, None, figures=figures, payload=_PAYLOAD)
    twice = await _gate(monkeypatch, None, figures=figures, ask=once, payload=_PAYLOAD)
    assert twice == once
    full = _full(twice)
    assert full.count(card_leads.UNREAD_LEAD) == 1
    assert full.count(card_leads.PRECONDITION_LEAD) == 1
    if figures != "2/2":
        assert full.count(_AGENT_QUESTION) == 1
    recovered = await _gate(monkeypatch, [{"type": "smtp", "status": "OK"}], figures=figures, ask=twice)
    full = _full(recovered)
    assert card_leads.UNREAD_LEAD not in full
    assert card_leads.PRECONDITION_LEAD not in full
    assert "85 workstations" in full


def test_the_keep_rule_keeps_a_blocker_sentence() -> None:
    assert scenario_mod._keeps_sentence("No security collector is linked.")
    assert scenario_mod._keeps_sentence("The healthcheck reports ERROR.")
    assert scenario_mod._keeps_sentence("Results would come back unscored.")
    assert not scenario_mod._keeps_sentence("The team reviewed the group.")
