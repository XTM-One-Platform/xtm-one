# SPDX-License-Identifier: Apache-2.0

"""What an open case waits on is one reading for the list, its filter, the case page and an agent (#7226).

A remediating case behind an open decision card, a ticket or a running loop step read "-" in the Cases list
and was in no value of its "Waits on" filter. Run on PostgreSQL with the real reads.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.ctem_case import CtemCase
from app.models.orchestration import OrchestrationExecution
from app.models.organization import Organization
from app.models.platform_timer import PlatformTimer
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.assignment_dispatch import ORDERING_KEY_CONTEXT
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.reporting import case_waits as waits
from app.services.ctem.reporting import cases_list_query as list_query
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
ASKED = NOW - timedelta(hours=12)


class _World:
    def __init__(self, session: AsyncSession, org: uuid.UUID, user: uuid.UUID, agent: uuid.UUID) -> None:
        self.session, self.org, self.user, self.agent = session, org, user, agent

    async def case(self, state: str = "remediating", **extra: Any) -> dict[str, Any]:
        """An open case in the store, and its list row as the history read leaves it."""
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=self.org,
            vertical="cyber",
            title="Upgrade Tomcat",
            remediation_kind="upgrade",
            keys=[f"upgrade:{uuid.uuid4()}"],
            pinned_issues=[],
            state=state,
            state_since=NOW - timedelta(days=1),
        )
        self.session.add(case)
        await self.session.commit()
        return {"id": str(case.id), "state": state, "owner_user_id": None, "waiting_on": None, **extra}

    async def card(self, key: str, payload: dict[str, Any] | None = None, **extra: Any) -> None:
        fields: dict[str, Any] = {"status": "blocked", "needs_human": True, "created_at": ASKED, **extra}
        self.session.add(
            WorkItem(id=uuid.uuid4(), user_id=self.user, title="SECRET", correlation_key=key, payload=payload, **fields)
        )
        await self.session.commit()

    async def run(self, case_id: str, status: str) -> uuid.UUID:
        run = AssignmentRun(
            id=uuid.uuid4(),
            agent_id=self.agent,
            status=status,
            created_at=NOW - timedelta(minutes=5),
            trigger_context={ORDERING_KEY_CONTEXT: case_id},
        )
        self.session.add(run)
        await self.session.commit()
        return run.id

    async def read(self, *rows: dict[str, Any]) -> list[dict[str, Any] | None]:
        asked = [dict(row) for row in rows]
        await stall.with_next_check(self.session, asked)
        await waits.with_waits(self.session, asked, self.org, now=NOW, catch_up_read=True)
        return [row["waits_on"] for row in asked]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemwaits", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        user = User(id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin")
        session.add_all([org, user])
        await session.flush()
        agent = Agent(id=uuid.uuid4(), name="Loop", user_id=user.id)
        session.add(agent)
        await session.commit()
        yield _World(session, org.id, user.id, agent.id)


def _ticket(at: datetime) -> dict[str, Any]:
    return {"key": "SEC-12", "status": "open", "at": at.isoformat(), "sync": {"state": "in_sync"}}


async def test_an_open_card_of_a_remediating_case_is_a_decision_and_never_named(world: _World) -> None:
    row = await world.case(tickets=[_ticket(NOW)])
    await world.card(f"ctem:stale-ticket:{row['id']}")
    [wait] = await world.read(row)
    assert wait == {"kind": "decision", "at": ASKED.isoformat(), "by": None, "gate": None, "facet": "person"}
    assert "SECRET" not in str(wait)
    now_filtered = list_query.answer(
        [{**row, "waits_on": wait}], list_query.ListQuery(filters={"waits_on": ("person",)}), NOW
    )
    assert len(now_filtered.rows) == 1
    assert now_filtered.facet_counts["waits_on"] == {"person": 1}


@pytest.mark.parametrize(
    ("key", "payload"),
    [
        ("openaev:detection-desk:execution-failure:inj-1:asset:host-1", {"case_ids": ["CASE"]}),
        ("openaev:detection-desk:gap:CASE:host-1:T1059:no-rule", {"ctem_case_id": "CASE"}),
        ("ctem:production-change:rule:42", {"changes": [{"case_id": "CASE"}]}),
        ("opencti:pir-desk:followup:rule-1", {"ctem_case_id": "CASE", "draft_scope": "hunt"}),
    ],
)
async def test_a_card_keyed_on_something_else_is_a_decision_of_its_case(world: _World, key: str, payload: Any) -> None:
    """The families the case page lists (#5740), so the list and the page agree."""
    row, other = await world.case(), await world.case()

    def named(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: named(v) for k, v in value.items()}
        if isinstance(value, list):
            return [named(v) for v in value]
        return row["id"] if value == "CASE" else value

    await world.card(key.replace("CASE", row["id"]), named(payload))
    mine, theirs = await world.read(row, other)
    assert mine is not None and mine["kind"] == "decision"
    assert theirs is not None and theirs["kind"] == "none"


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("ctem:stale-ticket:CASE", "none"),
        ("openaev:detection-desk:gap:CASE:host-1:T1059:no-rule", "none"),
        # The sweep holds a case on its hunt card until the card is closed (#5875).
        ("opencti:pir-desk:followup:rule-1", "decision"),
    ],
)
async def test_a_card_answered_keep_waiting_is_a_wait_only_where_the_sweep_says_so(
    world: _World, key: str, kind: str
) -> None:
    """#7227: the answer started no run, so the person owes nothing more; the list agrees with the sweep."""
    row = await world.case()
    payload = {"ctem_case_id": row["id"], "draft_scope": "hunt", "answer": {"option": "wait"}}
    ask = {"question": "Wait?", "options": [{"key": "wait", "label": "Wait", "keeps_waiting": True}]}
    await world.card(key.replace("CASE", row["id"]), payload, ask=ask)
    # The case page counts the open card in `decisions`: it must not disagree with the list.
    page = {**row, "waiting_on": {"gate": None, "by": None, "since": None, "decisions": 1}}
    for wait in await world.read(row, page):
        assert wait is not None and wait["kind"] == kind


async def test_a_filing_card_and_a_finished_card_are_no_wait(world: _World) -> None:
    row = await world.case()
    await world.card("opencti:pir-desk:followup:rule-1", {"ctem_case_id": row["id"], "draft_scope": "filing"})
    await world.card(f"ctem:stale-ticket:{row['id']}", status="done", completed_at=NOW)
    [wait] = await world.read(row)
    assert wait == {"kind": "none", "at": None, "facet": "nobody"}


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_a_loop_run_is_the_loop_at_work(world: _World, status: str) -> None:
    row = await world.case(tickets=[_ticket(NOW)])
    await world.run(row["id"], status)
    [wait] = await world.read(row)
    assert wait is not None and (wait["kind"], wait["facet"]) == ("loop", "agent")


async def test_a_pending_background_task_of_a_finished_run_is_the_loop_at_work(world: _World) -> None:
    row, other = await world.case(), await world.case()
    run = await world.run(row["id"], "completed")
    await world.run(other["id"], "completed")
    world.session.add(
        OrchestrationExecution(
            adapter=stall.BACKGROUND_TASK_ADAPTER, state="pending", payload={"parent_run_id": str(run)}
        )
    )
    await world.session.commit()
    mine, theirs = await world.read(row, other)
    assert mine is not None and mine["kind"] == "loop"
    assert theirs is not None and theirs["kind"] == "none"


async def test_an_armed_reminder_wins_over_a_ticket(world: _World) -> None:
    row = await world.case(tickets=[_ticket(NOW)])
    due = NOW + timedelta(days=2)
    world.session.add(
        PlatformTimer(
            user_id=world.user,
            agent_id=world.agent,
            correlation_key=f"ctem-loop-reminder:{row['id']}",
            due_at=due,
            payload={},
            state="armed",
        )
    )
    await world.session.commit()
    [wait] = await world.read(row)
    assert wait == {"kind": "check", "at": due.isoformat(), "facet": "time"}


async def test_a_ticket_is_named_with_its_window_only_while_it_is_ahead(world: _World) -> None:
    fresh = await world.case(tickets=[_ticket(NOW - timedelta(days=1))])
    stale = await world.case(tickets=[_ticket(NOW - timedelta(days=30))])
    ahead, over = await world.read(fresh, stale)
    end = (NOW + timedelta(days=6)).isoformat()
    assert ahead == {"kind": "ticket", "at": end, "ticket": "SEC-12", "facet": "ticket"}
    assert over == {"kind": "ticket", "at": None, "ticket": "SEC-12", "facet": "ticket"}


async def test_a_closed_case_waits_on_nothing(world: _World) -> None:
    row = await world.case("resolved", tickets=[_ticket(NOW)])
    await world.card(f"ctem:stale-ticket:{row['id']}")
    assert await world.read(row) == [None]


async def test_the_statements_do_not_grow_with_the_rows(world: _World) -> None:
    rows = [await world.case() for _ in range(12)]
    for row in rows:
        await world.card(f"ctem:stale-ticket:{row['id']}")
        await world.run(row["id"], "running")
    engine = world.session.get_bind()
    statements: list[str] = []

    def count(_c: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        await world.read(rows[0])
        one = len(statements)
        statements.clear()
        found = await world.read(*rows)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(found) == 12 and all(w is not None and w["kind"] == "decision" for w in found)
    assert 0 < len(statements) <= one


class _Broken:
    def begin_nested(self) -> Any:
        raise RuntimeError("store down")


async def test_an_unreadable_store_is_said_and_never_reads_as_no_next_check() -> None:
    row: dict[str, Any] = {"id": str(uuid.uuid4()), "state": "analyzing"}
    gated = {**row, "id": str(uuid.uuid4()), "waiting_on": {"gate": "ctem.mobilize", "by": "u1", "since": "2026-12-28"}}
    rows = [row, gated]
    await waits.with_waits(_Broken(), rows, None, now=NOW, catch_up_read=True)  # type: ignore[arg-type]
    assert rows[0]["waits_on"] == {"kind": "unknown", "at": None, "facet": None}
    assert rows[1]["waits_on"]["kind"] == "decision"


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        ({"state": "analyzing", "evidence_read": {"next_try_at": "2026-12-30"}, "waiting_on": {"gate": None}}, "read"),
        ({"state": "waiting_decision", "evidence_read": {"next_try_at": "2026-12-30"}}, "decision"),
        ({"state": "analyzing", "stalled_since": "2026-12-28"}, "stalled"),
        ({"state": "new", "catch_up": {"position": 3}}, "queued"),
        ({"state": "new", "catch_up_spent": True}, "spent"),
        ({"state": "analyzing", "catch_up": {"position": 3}}, "none"),
    ],
)
def test_the_order_of_the_reading(row: dict[str, Any], kind: str) -> None:
    found = waits.reading({"id": "c", **row}, waits.WaitReads(), NOW)
    assert found is not None and found["kind"] == kind
    assert found["facet"] == waits.FACET_OF[kind]


def test_the_sort_follows_the_date_then_the_backlog_and_leaves_no_step_last() -> None:
    rows: list[dict[str, Any]] = [
        {"id": "none", "state": "analyzing", "waits_on": {"kind": "none", "at": None}},
        {"id": "queued", "state": "new", "catch_up": {"position": 2}, "waits_on": {"kind": "queued", "at": None}},
        {"id": "late", "state": "analyzing", "waits_on": {"kind": "check", "at": "2026-12-30"}},
        {"id": "early", "state": "analyzing", "waits_on": {"kind": "decision", "at": "2026-12-28"}},
    ]
    found = list_query.sort_rows(rows, "waits_on", "asc", NOW, {})
    assert [row["id"] for row in found] == ["early", "late", "queued", "none"]
