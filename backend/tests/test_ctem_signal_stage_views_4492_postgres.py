"""The home exposure funnel's figures open the rows they count (#4492, retest FAIL of #4501).

``GET /ctem-signals?state=in_scope`` and ``state=validated`` keep every counted state of the
funnel stage (``SIGNAL_STAGE_VIEWS``), the signals of a closed case included, and the page
total equals the stage figure the counts give; ``recorded_since`` keeps the signals created
at or after it, the window of the 72 h "New signals in scope" tile.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_signals as signals
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemstage4492", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    cases = {}
    for title, state in (("closed", "resolved"), ("open", "remediating")):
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
        cases[title] = case
    await session.flush()
    # (stored state, case, created hours before AT)
    members = (
        ("new", None, 1),
        ("discarded", None, 1),
        ("to_validate", None, 1),
        ("to_validate", None, 100),
        ("watchlist", None, 2),
        ("confirmed", None, 3),
        ("case_opened", cases["open"], 4),
        ("case_opened", cases["closed"], 200),
    )
    for index, (state, case, hours) in enumerate(members):
        session.add(
            CtemSignal(
                organization_id=org.id,
                trigger_path="code_flaw",
                lens="inside",
                source_provider="github",
                subject_kind="host",
                subject_ref=f"h{index}.corp.example",
                dedupe_key=f"inside:test:h{index}",
                state=state,
                case_id=case.id if case is not None else None,
                decision={},
                evidence={},
                first_seen_at=AT,
                observed_at=AT,
                last_seen_at=AT,
                created_at=AT - timedelta(hours=hours),
                recorded_via="listener",
                recorded_by="system",
            )
        )
    await session.commit()
    return org.id


async def test_each_stage_view_lists_exactly_the_rows_its_figure_counts() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _world(session)
        _rows, _total, counts = await signals.list_signals(session, organization_id=org, recorded_by=None)
        pages = {}
        for view in signals.SIGNAL_STAGE_VIEWS:
            rows, total, _c = await signals.list_signals(session, organization_id=org, recorded_by=None, state=view)
            pages[view] = (total, sorted(r.subject_ref for r in rows))
        recent, n_recent, _c = await signals.list_signals(
            session,
            organization_id=org,
            recorded_by=None,
            state="in_scope",
            recorded_since=AT - timedelta(hours=72),
        )

    for view, members in signals.SIGNAL_STAGE_VIEWS.items():
        figure = sum(counts[s] for s in members)
        total, refs = pages[view]
        assert total == figure == len(refs), view
    # In scope: to_validate x2, watchlist, confirmed, an open case's signal, a closed case's signal.
    assert pages["in_scope"][0] == 6
    # Validated: confirmed and both case signals; to_validate and watchlist drop.
    assert pages["validated"][0] == 3
    # The 72 h window: the old to_validate (100 h) and the closed case's signal (200 h) drop.
    assert n_recent == 4 and len(recent) == 4


def test_an_unknown_state_is_refused() -> None:
    with pytest.raises(signals.SignalError):
        signals._check_filters("in_work", [], None)
