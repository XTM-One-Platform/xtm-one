"""#5149: a person opens the case's ticket from the case page (``POST /ctem/cases/{id}/ticket/open``).

The Community Edition path: no Mobilize decision, any open stage, any severity, the
person's create (``by_person``) so the daily cap never binds it; a second open answers
the same ticket; nothing opened answers 422 with a stable code.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import ctem_cases as api
from app.services import ctem_case_loop
from app.services import ctem_ticketing as tk


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _wire(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], calls: list[dict[str, Any]]) -> Any:
    case = SimpleNamespace(id=uuid.uuid4(), demo=False)

    async def _visible(_db: Any, _case_id: Any, _uid: str, _vertical: Any, **_kw: Any) -> Any:
        return ((case, [], None), {"id": str(case.id), "ticket": answer.get("ticket")})

    async def _acts_on(*_a: Any, **_kw: Any) -> None:
        return None

    async def _sync_one(_db: Any, _case: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return answer

    async def _empty(*_a: Any, **_kw: Any) -> list[str]:
        return []

    async def _publish(_pending: Any) -> None:
        return None

    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api, "visible_case", _visible)
    monkeypatch.setattr(api, "require_acts_on", _acts_on)
    monkeypatch.setattr(tk, "sync_one", _sync_one)
    monkeypatch.setattr(tk, "remediation_preconditions", _empty)
    monkeypatch.setattr(tk, "approved_steps", _empty)
    monkeypatch.setattr(ctem_case_loop, "publish_pending", _publish)
    return case


@pytest.mark.asyncio
async def test_a_person_opens_the_ticket_from_the_case_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    answer = {"connected": True, "action": "created", "ticket": {"key": "ITS-1"}, "notes": []}
    case = _wire(monkeypatch, answer, calls)
    db = _Db()
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=False, ctem_vertical=None)
    shown = await api.open_ctem_case_ticket(case.id, db=db, user=user)  # type: ignore[arg-type]
    assert shown["ticket"] == {"key": "ITS-1"} and db.commits == 1
    assert calls[0]["create"] is True and calls[0]["by_person"] is True


@pytest.mark.asyncio
async def test_nothing_opened_answers_422_not_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    answer = {"connected": True, "action": "none", "ticket": None, "notes": ["no ticket for this case"]}
    case = _wire(monkeypatch, answer, calls)
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=False, ctem_vertical=None)
    with pytest.raises(HTTPException) as raised:
        await api.open_ctem_case_ticket(case.id, db=_Db(), user=user)  # type: ignore[arg-type]
    detail: Any = raised.value.detail
    assert raised.value.status_code == 422 and detail["code"] == "not_opened"


@pytest.mark.asyncio
async def test_no_ticketing_answers_422_not_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    case = _wire(monkeypatch, {"connected": False, "reason": "no ticketing"}, calls)
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=False, ctem_vertical=None)
    with pytest.raises(HTTPException) as raised:
        await api.open_ctem_case_ticket(case.id, db=_Db(), user=user)  # type: ignore[arg-type]
    detail: Any = raised.value.detail
    assert raised.value.status_code == 422 and detail["code"] == "not_connected"


@pytest.mark.asyncio
async def test_a_person_create_is_never_capped() -> None:
    """The open route's by_person create: the daily cap of #2901 binds an agent only."""
    from app.services.organization_context import TicketingSync
    from tests.test_ctem_ticketing import NOW, FakeAdapter, FakeSession, _case

    adapter = FakeAdapter()

    class _Capped(FakeSession):
        async def execute(self, _statement: Any) -> Any:
            return type("R", (), {"scalar": lambda self: 99})()

    case = _case(severity="P3", state="new")
    done = await tk.sync_case(
        _Capped(),  # type: ignore[arg-type]
        case,
        adapter,  # type: ignore[arg-type]
        TicketingSync(max_tickets_per_day=1),
        integration="i",
        create=True,
        by_person=True,
        now=NOW,
    )
    assert done.action == "created" and adapter.created == 1
