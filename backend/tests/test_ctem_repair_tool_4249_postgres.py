"""``repair_ctem_signals`` on PostgreSQL (#4249): the agent side of the attack-surface repair routes.

A dry run answers what the route answers and writes nothing; an explicit ``dry_run: false``
moves the rows and a second dry run answers 0; a non-administrator is refused.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import database
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.services.builtin_tools.ctem_admin import NOT_ADMIN, REPAIR_TOOL, build_ctem_admin_tools
from app.services.ctem.scoping import surface_source
from app.services.ctem.signals.rollback import ROLLBACK_REASON_CODE
from app.services.ctem.surface import attack_surface as surface
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PASS_AT = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
NOW = PASS_AT + timedelta(hours=20)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemrepairtool4249", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _user(session: AsyncSession, *, admin: bool) -> uuid.UUID:
    user = User(
        id=uuid.uuid4(),
        email=f"repair-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Repair Tool Test",
        hashed_password="x",
        role="admin" if admin else "user",
    )
    session.add(user)
    await session.flush()
    return user.id


async def _case(session: AsyncSession, org: uuid.UUID, title: str, state: str) -> CtemCase:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=title,
        remediation_kind="close_exposure",
        keys=[f"exposure:{title}"],
        pinned_issues=[],
        state=state,
        state_since=PASS_AT,
    )
    session.add(case)
    await session.flush()
    return case


async def _call(user_id: uuid.UUID, **kwargs: Any) -> Any:
    """One call of the tool acting for *user_id*: its text answer (``NOT_ADMIN``) or the JSON body."""
    _, executor = build_ctem_admin_tools(user_id=str(user_id))
    handler = executor.handler(REPAIR_TOOL)
    assert handler is not None
    text = str(await handler(**kwargs))
    return text if text.startswith("Refused") else json.loads(text)


def _signal(org: uuid.UUID, host: str, case: CtemCase) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path="new_exposure",
        lens="outside",
        source_provider="censys",
        subject_kind="host",
        subject_ref=host,
        dedupe_key=f"outside:{surface_source.SOURCE}:{host}:port:443/tcp",
        state="case_opened",
        case_id=case.id,
        decision={"outcome": "case", "state": "confirmed"},
        evidence={"rolled_back": ROLLBACK_REASON_CODE},
        first_seen_at=PASS_AT,
        observed_at=PASS_AT,
        last_seen_at=PASS_AT,
        recorded_via="listener",
        recorded_by="system",
    )


async def test_the_tool_dry_runs_by_default_applies_on_false_and_refuses_a_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as sessions:
        monkeypatch.setattr(database, "async_session", sessions)
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            admin = await _user(session, admin=True)
            member = await _user(session, admin=False)
            closed = await _case(session, org.id, "dev.corp.example", "resolved")
            still_open = await _case(session, org.id, "shop.corp.example", "new")
            stranded = [_signal(org.id, "dev.corp.example", closed), _signal(org.id, "www.corp.example", closed)]
            held = _signal(org.id, "shop.corp.example", still_open)
            session.add_all([*stranded, held])
            await session.commit()
            stranded_ids = {str(s.id) for s in stranded}
            held_id, closed_id = held.id, closed.id
            # The route's own function, as the REST route calls it: the reference counts.
            route = await surface.repair_rolled_back_case_opened(session, org.id, dry_run=True)
            await session.rollback()

        refused = await _call(member, kind="rolled_back_case_opened", dry_run=False)
        dry = await _call(admin, kind="rolled_back_case_opened")
        async with sessions() as session:
            after_dry = {r.id: r.state for r in (await session.execute(select(CtemSignal))).scalars()}
        applied = await _call(admin, kind="rolled_back_case_opened", dry_run=False)
        again = await _call(admin, kind="rolled_back_case_opened", dry_run=True)
        async with sessions() as session:
            rows = {r.id: r for r in (await session.execute(select(CtemSignal))).scalars()}

    assert refused == NOT_ADMIN
    assert (dry["kind"], dry["dry_run"], dry["discarded"], dry["cases"]) == ("rolled_back_case_opened", True, 2, 1)
    assert (dry["discarded"], dry["cases"]) == (route["discarded"], route["cases"])
    assert {s["id"] for s in dry["signals"]} == stranded_ids
    assert set(after_dry.values()) == {"case_opened"}
    assert (applied["dry_run"], applied["discarded"]) == (False, 2)
    assert (again["dry_run"], again["discarded"], again["signals"]) == (True, 0, [])
    for row_id, row in rows.items():
        if str(row_id) in stranded_ids:
            assert (row.state, row.case_id) == ("discarded", closed_id)
    assert rows[held_id].state == "case_opened"


async def test_the_new_hosts_kind_answers_the_route_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        monkeypatch.setattr(database, "async_session", sessions)
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            admin = await _user(session, admin=True)
            await session.commit()
            route = await surface.repair_partial_read_new_hosts(session, org.id, dry_run=True)

        answer = await _call(admin, kind="new_hosts")

    assert answer == {"kind": "new_hosts", **route}
    assert answer["dry_run"] is True
