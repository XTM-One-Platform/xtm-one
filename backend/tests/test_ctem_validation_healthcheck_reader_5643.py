# SPDX-License-Identifier: Apache-2.0
"""#5643: a company-managed validation gate reads its healthcheck as a person, or says why it could not.

Pinned without a database and without OpenAEV:
- a company-managed item (no owning user) is read as the person its filing run acts for, else the
  decision's recipient (``work_item._case_reader``), so the healthcheck read gets an identity;
- a gate read through that identity: OK leaves the card as written, ERROR leads it;
- when no identity resolves and nothing is recorded, the card leads with the unread line and its reason;
- an OpenAEV-side read failure (HTTP error) says so on the card and to the filing agent (#5507);
- the recommendation is the agent's in every case (#7190).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as work_item_mod
from app.services.ctem.core import card_leads
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_healthcheck as healthcheck

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_SCENARIO_ID = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_ASK: dict[str, Any] = {
    "question": "Launch the scenario on its default scope?",
    "context": "The scenario targets 85 workstations.",
    "options": [
        {"key": "A", "label": "Launch on the default scope", "effect": "Runs on the 85 assets of All Windows."},
        {"key": "B", "label": "Launch on the sample", "effect": "Runs on 3 assets: the Windows sample group."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _event() -> SimpleNamespace:
    return SimpleNamespace(
        kind="scenario",
        at=_NOW - timedelta(hours=1),
        from_value="2/2",
        to_value=_SCENARIO_ID,
        reason="Desktop client exploitation",
        evidence=f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
    )


async def _gate(monkeypatch: pytest.MonkeyPatch, user_id: object, read: Any) -> tuple[Any, list[object]]:
    """The completed card of a validation gate read as *user_id*; *read* answers the healthcheck read."""
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)
    readers: list[object] = []

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: [_event()]}

    async def _creds(_db: Any, user: str, _provider: str, **_k: Any) -> Any:
        readers.append(user)
        return ("https://aev.example.com", {"Authorization": "Bearer t"})

    async def _scope(*_a: Any, **_k: Any) -> None:
        return None

    async def _api(*_a: Any, **_k: Any) -> Any:
        if read is None:
            return None, "HTTP 500"

        class _Resp:
            content = b"[]"

            def json(self) -> Any:
                return read

        return _Resp(), None

    from app.integrations.providers.openaev import _common
    from app.services.ctem.core import product_credentials

    monkeypatch.setattr(case_history, "events_of", _events_of)
    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(healthcheck, "_scope_like_the_tools", _scope)
    monkeypatch.setattr(_common, "_api", _api)
    out = await scenario_ask.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _ASK,
        payload={"gate": "ctem.validation.non_readonly"},
        user_id=user_id,
    )
    return out, readers


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


def test_a_company_managed_item_is_read_as_the_run_person_else_the_recipient() -> None:
    owner, person, recipient = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    writer = SimpleNamespace(run_person_id=person)
    assert work_item_mod._case_reader(owner, writer, recipient) == owner
    assert work_item_mod._case_reader(None, writer, recipient) == person
    assert work_item_mod._case_reader(None, SimpleNamespace(run_person_id=None), recipient) == recipient
    assert work_item_mod._case_reader(None, SimpleNamespace(), None) is None


async def test_a_company_managed_gate_reads_its_healthcheck_as_the_run_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person = uuid.uuid4()
    reader = work_item_mod._case_reader(None, SimpleNamespace(run_person_id=person))
    ok, readers = await _gate(monkeypatch, reader, [{"type": "smtp", "status": "OK"}])
    # The healthcheck and the scenario's injects (#6665), both read as the run's person.
    assert readers == [str(person)] * 2
    assert ok["recommendation"] == "A"
    assert card_leads.UNREAD_LEAD not in _full(ok)
    error, _ = await _gate(monkeypatch, reader, [{"type": "security_system_collector", "status": "ERROR"}])
    assert card_leads.HEALTHCHECK_LEAD in str(error["context"])
    assert error["recommendation"] == "A"


async def test_no_reader_keeps_the_recommendation_and_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    out, readers = await _gate(monkeypatch, None, [{"type": "smtp", "status": "OK"}])
    assert readers == []
    full = _full(out)
    assert healthcheck.UNREAD_LINE in str(out["context"])
    assert healthcheck.NO_READER in full
    assert out["recommendation"] == "A"


async def test_an_openaev_read_failure_keeps_the_recommendation_and_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    healthcheck.take_warnings()
    out, readers = await _gate(monkeypatch, "u-1", None)
    assert readers == ["u-1"] * 2
    assert healthcheck.UNREAD_LINE in str(out["context"])
    assert out["recommendation"] == "A"
    (warning,) = healthcheck.take_warnings()
    assert "option A" in warning and "could not be read" in warning


def test_an_unread_card_is_idempotent() -> None:
    once = healthcheck.apply_errors(_ASK, None, reason=healthcheck.NO_READER)
    twice = healthcheck.apply_errors(once, None, reason=healthcheck.NO_READER)
    assert once["recommendation"] == "A"
    assert twice == once
    assert _full(twice).count(card_leads.UNREAD_LEAD) == 1
