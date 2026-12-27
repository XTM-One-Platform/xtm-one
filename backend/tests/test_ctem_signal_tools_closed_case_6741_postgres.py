"""The signal tools list and count the signals of closed cases, on PostgreSQL (#6741).

``list_ctem_signals`` counted them as ``case_closed`` and its schema refused that state filter, so an
agent read a number and no ids. The answers are read here through the tools themselves, for an
administrator and for a person who is not one; each row says whether its case is still open.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import database
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.role import Role
from app.models.user import User
from app.services import capabilities as caps
from app.services import ctem_signals as signals
from app.services.builtin_tools.ctem_admin import COUNT_TOOL, NOT_ADMIN, build_ctem_admin_tools
from app.services.builtin_tools.ctem_signals import build_ctem_signal_tools
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
#: Host of each signal to the state its row reads for its case.
CASE_STATE = {"closed.corp.example": "closed", "open.corp.example": "open", "free.corp.example": None}


@pytest.fixture(autouse=True)
def _fresh_capabilities() -> Iterator[None]:
    """The default role read here is this file's, and no other test reads it after."""
    caps.invalidate_cache()
    yield
    caps.invalidate_cache()


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemtools6741", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _user(session: AsyncSession, *, admin: bool) -> str:
    user = User(
        id=uuid.uuid4(),
        email=f"signals-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Signal Tools Test",
        hashed_password="x",
        role="admin" if admin else "user",
    )
    session.add(user)
    await session.flush()
    return str(user.id)


async def _world(session: AsyncSession) -> tuple[str, str]:
    """An administrator and a member; each host's signal recorded once for the member, once for the system.

    The default role carries no CTEM view here, so the member reads the signals recorded for them alone.
    """
    session.add(Role(name="Default", capabilities=["chat.use"], builtin_key=caps.DEFAULT_KEY, platform_default=True))
    admin, member = await _user(session, admin=True), await _user(session, admin=False)
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    cases: dict[str, uuid.UUID | None] = {"free.corp.example": None}
    for host, state in (("closed.corp.example", "resolved"), ("open.corp.example", "remediating")):
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title=host,
            remediation_kind="close_exposure",
            keys=[f"exposure:{host}"],
            pinned_issues=[],
            state=state,
            state_since=AT,
        )
        session.add(case)
        await session.flush()
        cases[host] = case.id
    for recorded_by in (member, "system"):
        for host, case_id in cases.items():
            session.add(
                CtemSignal(
                    organization_id=org.id,
                    trigger_path="code_flaw",
                    lens="inside",
                    source_provider="github",
                    subject_kind="host",
                    subject_ref=host,
                    subject_label=host,
                    dedupe_key=f"inside:test:{host}",
                    state="case_opened" if case_id else "watchlist",
                    case_id=case_id,
                    decision={"outcome": "case", "state": "confirmed"},
                    evidence={},
                    first_seen_at=AT,
                    observed_at=AT,
                    last_seen_at=AT,
                    recorded_via="listener",
                    recorded_by=recorded_by,
                )
            )
    await session.commit()
    return admin, member


async def _list(user_id: str, **kwargs: Any) -> dict[str, Any]:
    _, executor = build_ctem_signal_tools(user_id=user_id)
    handler = executor.handler("list_ctem_signals")
    assert handler is not None
    answer: dict[str, Any] = json.loads(str(await handler(**kwargs)))
    return answer


async def _count(user_id: str, **kwargs: Any) -> str:
    _, executor = build_ctem_admin_tools(user_id=user_id)
    handler = executor.handler(COUNT_TOOL)
    assert handler is not None
    return str(await handler(**kwargs))


async def test_the_state_filters_split_open_and_closed_cases_for_both_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        monkeypatch.setattr(database, "async_session", sessions)
        async with sessions() as session:
            admin, member = await _world(session)
        # The administrator reads both recorders' signals, the member their own.
        for user_id, each in ((admin, 2), (member, 1)):
            for extra in ({}, {"trigger_path": "code_flaw"}, {"compact": True}):
                every = await _list(user_id, **extra)
                assert every["total"] == 3 * each
                assert every["scope"]["applied"] == ("organization" if user_id == admin else "own")
                for state, case_state in (("case_closed", "closed"), ("case_opened", "open")):
                    page = await _list(user_id, state=state, **extra)
                    assert page["total"] == every["counts"][state] == len(page["signals"]) == each
                    # The stored state is the same for both: case_state tells them apart.
                    assert {(r["state"], r["case_state"]) for r in page["signals"]} == {("case_opened", case_state)}
        for state in ("case_closed", "case_opened"):
            counted = json.loads(await _count(admin, state=state))
            assert counted["total"] == (await _list(admin, state=state))["total"] == 2
            assert counted["rows"] == [{"state": state, "count": 2}]
        assert await _count(member, state="case_closed") == NOT_ADMIN


async def test_every_shape_of_a_row_says_the_state_of_its_case(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        monkeypatch.setattr(database, "async_session", sessions)
        async with sessions() as session:
            _admin, member = await _world(session)
        full = (await _list(member))["signals"]
        assert {r["subject"]["ref"]: r["case_state"] for r in full} == CASE_STATE
        assert tuple(full[0]) == signals.SIGNAL_KEYS
        compact = (await _list(member, compact=True))["signals"]
        assert {r["subject_label"]: r["case_state"] for r in compact} == CASE_STATE
        assert tuple(compact[0]) == signals.COMPACT_SIGNAL_KEYS
        for row in full:
            assert (await _list(member, signal_id=row["id"]))["signals"] == [row]
        by_id = {r["id"]: r["case_state"] for r in full}
        for short in (False, True):
            kept = (await _list(member, compact=short, fields=["id", "case_state"]))["signals"]
            assert all(set(r) == {"id", "case_state"} for r in kept)
            assert {r["id"]: r["case_state"] for r in kept} == by_id


async def test_a_full_page_reads_its_cases_once() -> None:
    async with _database() as sessions, sessions() as session:
        await _world(session)
        org = (await session.execute(Organization.__table__.select())).first()
        assert org is not None
        page, total, _counts = await signals.list_signals(session, organization_id=org.id, recorded_by=None)
        sent: list[str] = []
        event.listen(session.get_bind(), "before_cursor_execute", lambda _c, _cur, sql, *_a: sent.append(sql))
        states = await signals.page_case_states(session, page)
        read = len(sent)
        assert await signals.page_case_states(session, [r for r in page if r.case_id is None]) == {}
        by_id = {r.case_id: await signals.signal_case_state(session, r) for r in page if r.case_id is not None}

    assert total == 6 and read == 1
    assert states == by_id and sorted(states.values()) == ["closed", "open"]
    # The REST shape is unchanged: the tool adds the key, to_dict never carries it.
    assert "case_state" not in signals.to_dict(page[0])
