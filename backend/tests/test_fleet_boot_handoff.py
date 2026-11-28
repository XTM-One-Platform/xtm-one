"""One-off boot handoffs of a fleet's decisions (#2871): the pure rules.

The click path they reuse (``decision_router.answer_decision``) is covered by
its own tests; here, what a handoff chooses and that it acts only once and
only where its fleet lives.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import fleet_boot_handoff as fbh


def _ask(recommendation: str | None) -> dict[str, Any]:
    ask: dict[str, Any] = {"question": "Open the ticket?", "options": [{"key": "A", "label": "Open"}, {"key": "B"}]}
    if recommendation is not None:
        ask["recommendation"] = recommendation
    return ask


def test_the_recommended_option_is_what_an_agreeing_person_clicks() -> None:
    assert fbh.recommended_option(_ask("a")) == "A"
    assert fbh.recommended_option(_ask("B")) == "B"


def test_no_recommendation_leaves_the_decision_open() -> None:
    assert fbh.recommended_option(_ask(None)) is None
    assert fbh.recommended_option(_ask("Z")) is None
    assert fbh.recommended_option(None) is None


def test_a_tool_approval_is_approved() -> None:
    assert fbh.recommended_option(None, approval=True) == "approve"


def test_the_decision_scope_is_the_home_members_never_the_connected_agents() -> None:
    sql = str(fbh.home_member_agents_query(uuid.uuid4()).compile(compile_kwargs={"literal_binds": True}))
    assert "fleet_members.role = 'member'" in sql
    assert "connected" not in sql


def test_every_keyed_gate_is_pinned_run() -> None:
    gates = [{"key": "its-ticket", "impact": "low"}, {"key": "aev-check"}, {"impact": "high"}, "bad"]
    assert fbh.run_pins(gates) == {"its-ticket": "run", "aev-check": "run"}
    assert fbh.run_pins(None) == {}


def test_the_handoff_names_its_approver_and_date() -> None:
    (handoff,) = fbh.HANDOFFS
    assert handoff.fleet_id == uuid.UUID("e39a3b24-2927-4196-97d6-9fb0a48a3677")
    assert "samuel.hassine@filigran.io" in handoff.note
    assert "28 Nov 2026" in handoff.note
    assert fbh.ANSWER_SURFACE in __import__("app.services.decision_router", fromlist=["SURFACES"]).SURFACES


class _Session:
    def __init__(self, fleet: Any) -> None:
        self._fleet = fleet

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, _model: Any, _id: Any) -> Any:
        return self._fleet


@pytest.mark.asyncio
async def test_a_database_without_the_fleet_is_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Session(None))
    handoff = fbh.BootHandoff(key="k", fleet_id=uuid.uuid4(), approver_email="a@b.c", approved_on="today")
    assert await fbh.apply_handoff(handoff) is False


class _AnswerSession(_Session):
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_each_answer_names_the_handoff_as_its_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    """#2891: the stamp reads 'by system:boot-handoff:<key> on behalf of' the approver, as the audit row does."""
    import app.core.database as database

    approver = object()
    monkeypatch.setattr(database, "async_session", lambda: _AnswerSession(approver))

    async def _decisions(_db: Any, _fleet: Any) -> list[tuple[str, dict[str, Any] | None, bool]]:
        return [("work_item:x", _ask("A"), False), ("run:y", None, True)]

    calls: list[tuple[Any, dict[str, Any]]] = []

    async def _answer(_db: Any, raw_id: str, user: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((user, {"raw_id": raw_id, **kwargs}))
        return {}

    monkeypatch.setattr(fbh, "_open_decisions", _decisions)
    monkeypatch.setattr("app.services.decision_router.answer_decision", _answer)
    handoff = fbh.BootHandoff(key="k", fleet_id=uuid.uuid4(), approver_email="a@b.c", approved_on="today")
    assert await fbh._answer_all(handoff.fleet_id, uuid.uuid4(), handoff) == (2, 0, 0)
    assert [kwargs["acting_as"] for _user, kwargs in calls] == ["system:boot-handoff:k"] * 2
    assert all(user is approver for user, _kwargs in calls)
    assert [kwargs["option"] for _user, kwargs in calls] == ["A", "approve"]


@pytest.mark.asyncio
async def test_a_handoff_already_marked_never_runs_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Session(object()))

    async def _marked(_db: Any, _handoff: Any) -> bool:
        return True

    monkeypatch.setattr(fbh, "_done", _marked)
    handoff = fbh.BootHandoff(key="k", fleet_id=uuid.uuid4(), approver_email="a@b.c", approved_on="today")
    assert await fbh.apply_handoff(handoff) is False
