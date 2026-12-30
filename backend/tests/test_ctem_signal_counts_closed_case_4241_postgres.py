"""A ``case_opened`` signal of a closed case is no live work in the signal counts (#4241).

A case closed by ``update_case`` (or any other close) keeps its member signals
``case_opened``: a failed retest or a person reopens it. The counts by state, the
``case_opened`` filter, the per-path counts and ``count_signals`` read the case's state:
the signal of a closed case counts under ``case_closed``, and counts again as
``case_opened`` once its case reopens. Nothing stored changes.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.signals import signals
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemcounts4241", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> tuple[uuid.UUID, CtemCase, CtemCase]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    cases = []
    for title, state in (("closed.corp.example", "resolved"), ("open.corp.example", "remediating")):
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title=title,
            remediation_kind="close_exposure",
            keys=[f"exposure:{title}"],
            pinned_issues=[],
            state=state,
            state_since=AT,
        )
        session.add(case)
        cases.append(case)
    await session.flush()
    members: tuple[tuple[str, CtemCase | None], ...] = (
        ("closed.corp.example", cases[0]),
        ("open.corp.example", cases[1]),
        ("free.corp.example", None),
    )
    for index, (host, member_of) in enumerate(members):
        session.add(
            CtemSignal(
                organization_id=org.id,
                trigger_path="code_flaw",
                lens="inside",
                source_provider="github",
                subject_kind="host",
                subject_ref=host,
                dedupe_key=f"inside:test:{host}:{index}",
                state="case_opened" if member_of is not None else "watchlist",
                case_id=member_of.id if member_of is not None else None,
                decision={"outcome": "case", "state": "confirmed"},
                evidence={},
                first_seen_at=AT,
                observed_at=AT,
                last_seen_at=AT,
                recorded_via="listener",
                recorded_by="system",
            )
        )
    await session.commit()
    return org.id, cases[0], cases[1]


async def test_a_closed_case_signal_counts_apart_and_again_once_the_case_reopens() -> None:
    async with _database() as sessions, sessions() as session:
        org, closed, opened = await _world(session)

        rows, total, counts = await signals.list_signals(session, organization_id=org, recorded_by=None)
        listed, n_listed, _ = await signals.list_signals(
            session, organization_id=org, recorded_by=None, state="case_opened"
        )
        by_path = (await signals.path_activity(session, organization_id=org, recorded_by=None, since=AT)).counts
        facets = await signals.signal_facets(session, organization_id=org, recorded_by=None)
        _all, by_state = await signals.count_signals(session, organization_id=org, recorded_by=None, group_by=["state"])
        n_open, _ = await signals.count_signals(
            session, organization_id=org, recorded_by=None, group_by=["state"], state="case_opened"
        )
        _all, by_case = await signals.count_signals(
            session, organization_id=org, recorded_by=None, group_by=["case_state"]
        )
        # UX r1 B1 on #4262: the case_closed count opens its own rows, and a row says its case's state.
        closed_rows, n_closed, _ = await signals.list_signals(
            session, organization_id=org, recorded_by=None, state=signals.CASE_CLOSED_COUNT
        )
        compact, _n, _c = await signals.list_signals(session, organization_id=org, recorded_by=None, compact=True)
        row_case_state = {r["case_id"]: r["case_state"] for r in compact}

        # A person reopens the resolved case: its signal is live work again.
        closed.state = "remediating"
        await session.commit()
        after_rows, _after_total, reopened = await signals.list_signals(session, organization_id=org, recorded_by=None)
        n_after, _ = await signals.count_signals(
            session, organization_id=org, recorded_by=None, group_by=["state"], state="case_opened"
        )
        stored = {s.case_id: s.state for s in after_rows}

    assert total == 3 and len(rows) == 3
    assert (counts["case_opened"], counts[signals.CASE_CLOSED_COUNT], counts["watchlist"]) == (1, 1, 1)
    assert n_listed == 1 and [r.case_id for r in listed] == [opened.id]
    assert (by_path["code_flaw"]["case_opened"], by_path["code_flaw"][signals.CASE_CLOSED_COUNT]) == (1, 1)
    assert (facets["state"]["case_opened"], facets["state"][signals.CASE_CLOSED_COUNT]) == (1, 1)
    assert {r["state"]: r["count"] for r in by_state} == {
        "case_opened": 1,
        signals.CASE_CLOSED_COUNT: 1,
        "watchlist": 1,
    }
    assert n_open == 1
    assert n_closed == 1 and [r.case_id for r in closed_rows] == [closed.id]
    assert row_case_state == {str(closed.id): "closed", str(opened.id): "open", None: None}
    assert {r["case_state"]: r["count"] for r in by_case} == {"open": 1, "closed": 1, None: 1}
    assert (reopened["case_opened"], reopened[signals.CASE_CLOSED_COUNT]) == (2, 0)
    assert n_after == 2
    # Nothing stored moved: the closed case kept its signal in case_opened throughout.
    assert stored[closed.id] == "case_opened" and stored[opened.id] == "case_opened"


async def test_a_signal_read_by_id_says_the_state_of_its_case_as_its_row_does() -> None:
    """#4277: ``GET /ctem-signals/{id}`` carries ``case_state``, so the trace chip matches the list row."""
    async with _database() as sessions, sessions() as session:
        org, closed, opened = await _world(session)
        rows, _total, _counts = await signals.list_signals(session, organization_id=org, recorded_by=None)
        by_id: dict[uuid.UUID | None, str | None] = {}
        for row in rows:
            read = await signals.get_signal(session, row.id, organization_id=org, recorded_by=None)
            assert read is not None
            by_id[row.case_id] = await signals.signal_case_state(session, read)
        compact, _n, _c = await signals.list_signals(session, organization_id=org, recorded_by=None, compact=True)
        row_case_state = {(uuid.UUID(r["case_id"]) if r["case_id"] else None): r["case_state"] for r in compact}

    assert by_id == {closed.id: "closed", opened.id: "open", None: None}
    assert by_id == row_case_state


async def test_a_signal_read_by_id_carries_the_progress_of_its_case() -> None:
    """#4447: ``case_progress`` places the stages after "Case opened"; a demo case is an administrator's read."""
    async with _database() as sessions, sessions() as session:
        org, closed, opened = await _world(session)
        closed.resolution_kind = "fixed"
        await session.commit()
        rows, _total, _counts = await signals.list_signals(session, organization_id=org, recorded_by=None)
        by_case = {row.case_id: await signals.signal_case_progress(session, row, admin=False) for row in rows}
        closed_id, opened_id = closed.id, opened.id
        member = next(row for row in rows if row.case_id == opened_id)
        opened.demo = True
        await session.flush()
        hidden = await signals.signal_case_progress(session, member, admin=False)
        shown = await signals.signal_case_progress(session, member, admin=True)

    assert by_case[None] is None
    assert (by_case[closed_id]["stage"], by_case[closed_id]["status"]) == ("close", "passed")
    assert by_case[closed_id]["resolution_kind"] == "fixed"
    assert (by_case[opened_id]["stage"], by_case[opened_id]["status"]) == ("mobilize", "current")
    assert hidden is None and shown is not None and shown["stage"] == "mobilize"
