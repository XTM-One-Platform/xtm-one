"""The provider-added rollback and its one-off repair on PostgreSQL (#4204).

A rolled-back signal that opened a case the rollback closes ends ``discarded`` with
its ``case_id`` kept; one whose case another open member keeps open stays
``case_opened``. The repair moves exactly the rolled-back ``case_opened`` signals of
a closed case, a dry run writes nothing and a second run lists none.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.ctem_surface_pass import CtemSurfacePass
from app.models.organization import Organization
from app.services.ctem.scoping import surface_source
from app.services.ctem.signals.rollback import ROLLBACK_REASON_CODE
from app.services.ctem.surface import attack_surface as surface
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PASS_AT = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
NOW = PASS_AT + timedelta(hours=20)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemrollback4204", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _case(session: AsyncSession, org: uuid.UUID, title: str, state: str = "new") -> CtemCase:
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


def _signal(
    org: uuid.UUID,
    host: str,
    case: CtemCase | None,
    *,
    first_seen: datetime = PASS_AT,
    evidence: dict[str, Any] | None = None,
) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path="new_exposure",
        lens="outside",
        source_provider="censys",
        subject_kind="host",
        subject_ref=host,
        dedupe_key=f"outside:{surface_source.SOURCE}:{host}:port:443/tcp",
        state="case_opened" if case is not None else "confirmed",
        case_id=case.id if case is not None else None,
        decision={"outcome": "case", "state": "confirmed"},
        evidence=evidence or {},
        first_seen_at=first_seen,
        observed_at=first_seen,
        last_seen_at=first_seen,
        recorded_via="listener",
        recorded_by="system",
    )


def _member(case: CtemCase, signal: CtemSignal) -> CtemCaseIssue:
    return CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True)


async def test_the_rollback_discards_the_signals_of_the_cases_it_closes_and_keeps_the_held_ones() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        session.add_all(
            [
                CtemSurfacePass(organization_id=org, at=PASS_AT - timedelta(hours=6), provider="shodan"),
                CtemSurfacePass(organization_id=org, at=PASS_AT, provider="shodan+censys"),
            ]
        )
        closing = await _case(session, org, "dev.corp.example")
        held = await _case(session, org, "shop.corp.example")
        alone = _signal(org, "dev.corp.example", closing)
        kept = _signal(org, "shop.corp.example", held)
        unopened = _signal(org, "api.corp.example", None)
        session.add_all([alone, kept, unopened])
        await session.flush()
        session.add_all(
            [
                _member(closing, alone),
                _member(held, kept),
                CtemCaseIssue(case_id=held.id, source="opencti", external_id="vuln--older", open=True),
            ]
        )
        await session.commit()

        result = await surface.rollback_provider_added_pass(session, org, dry_run=False, now=NOW)
        result.pop("pending", None)
        await session.commit()
        session.expire_all()
        rows = {r.id: r for r in (await session.execute(select(CtemSignal))).scalars()}
        cases = {c.id: c for c in (await session.execute(select(CtemCase))).scalars()}

    assert result["signals"] == 3
    assert result["cases_closed"] == [str(closing.id)]
    assert result["cases_kept_open"] == [str(held.id)]
    assert cases[closing.id].state == "resolved"
    assert cases[held.id].state == "new"
    assert (rows[alone.id].state, rows[alone.id].case_id) == ("discarded", closing.id)
    assert (rows[kept.id].state, rows[kept.id].case_id) == ("case_opened", held.id)
    assert rows[unopened.id].state == "discarded"
    for row in rows.values():
        assert row.evidence["rolled_back"] == ROLLBACK_REASON_CODE
        assert row.decision is not None and row.decision["outcome"] == "discarded"


async def test_the_repair_moves_only_the_stranded_rows_and_a_second_run_lists_none() -> None:
    rolled = {"rolled_back": ROLLBACK_REASON_CODE}
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        closed = await _case(session, org, "dev.corp.example", state="resolved")
        still_open = await _case(session, org, "shop.corp.example")
        other_closed = await _case(session, org, "old.corp.example", state="resolved")
        stranded = [
            _signal(org, "dev.corp.example", closed, evidence=rolled),
            _signal(org, "www.corp.example", closed, evidence=rolled),
        ]
        on_open_case = _signal(org, "shop.corp.example", still_open, evidence=rolled)
        never_rolled = _signal(org, "old.corp.example", other_closed)
        session.add_all([*stranded, on_open_case, never_rolled])
        await session.commit()
        closed_id, open_id, never_id = closed.id, on_open_case.id, never_rolled.id
        stranded_ids = {s.id for s in stranded}

        dry = await surface.repair_rolled_back_case_opened(session, org, dry_run=True, now=NOW)
        await session.commit()
        session.expire_all()
        after_dry = {r.id: r.state for r in (await session.execute(select(CtemSignal))).scalars()}

        first = await surface.repair_rolled_back_case_opened(session, org, dry_run=False, now=NOW)
        await session.commit()
        session.expire_all()
        rows = {r.id: r for r in (await session.execute(select(CtemSignal))).scalars()}

        second = await surface.repair_rolled_back_case_opened(session, org, dry_run=True, now=NOW)

    assert (dry["dry_run"], dry["discarded"], dry["cases"]) == (True, 2, 1)
    assert {s["id"] for s in dry["signals"]} == {str(i) for i in stranded_ids}
    assert set(after_dry.values()) == {"case_opened"}
    assert (first["discarded"], second["discarded"]) == (2, 0)
    for signal_id in stranded_ids:
        assert (rows[signal_id].state, rows[signal_id].case_id) == ("discarded", closed_id)
    assert rows[open_id].state == "case_opened"
    assert rows[never_id].state == "case_opened"
