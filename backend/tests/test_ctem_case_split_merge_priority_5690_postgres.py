"""#5690: a split-born case and a merge survivor take the severity and SLA of the cases they absorb.

Before the fix ``ctem_cases_store.create_manual_case`` created the new case with no severity and no
SLA, and ``merge_cases`` kept the survivor's own (none for a split-born case): since #5672 folds every
emptied split source through a merge, every full split lost its P1 and its SLA. The boot repair gives
the open cases left with no severity the one of their open members or of their split history.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_merge, case_severity
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core import clock
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemsplitprio", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _gate_opens_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope gate decides ``case`` on every source signal: these tests are about the case store."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def evaluate(db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


def _tomcat(ext: str, cve: str, cvss: float) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ext,
        name=cve,
        cve=cve,
        product="Tomcat",
        vendor="Apache",
        fixed_version="9.0.98",
        cvss=cvss,
    )


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _case(org_id: uuid.UUID, title: str, severity: str | None, sla: datetime | None) -> CtemCase:
    return CtemCase(
        organization_id=org_id,
        vertical="cyber",
        title=title,
        remediation_kind="manual",
        keys=[],
        pinned_issues=[],
        state="analyzing",
        state_since=NOW,
        severity=severity,
        sla_due_at=sla,
        created_at=NOW,
    )


async def test_a_full_split_of_a_p1_case_keeps_its_priority_and_sla() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_tomcat("v1", "CVE-1", 9.8)], now=NOW
        )
        source = (await session.execute(select(CtemCase))).scalar_one()
        source_id, sla = source.id, source.sla_due_at
        assert source.severity == "P1" and sla is not None
        await session.commit()

        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat on the DMZ",
            member_ids=["opencti:v1"],
            visible={"opencti:v1"},
            actor="someone",
            now=NOW + timedelta(hours=1),
        )
        await session.commit()

        assert await session.get(CtemCase, source_id) is None
        assert new.severity == "P1"
        assert clock.as_utc(new.sla_due_at) == clock.as_utc(sla)
        assert new.due_at is not None


async def test_a_partial_split_moves_the_critical_and_reranks_the_source() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        critical, low = _tomcat("v1", "CVE-1", 9.8), _tomcat("v2", "CVE-2", 2.0)
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=[critical, low], now=NOW)
        source = (await session.execute(select(CtemCase))).scalar_one()
        assert source.severity == "P1"
        await session.commit()

        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="The critical one",
            member_ids=["opencti:v1"],
            visible={"opencti:v1", "opencti:v2"},
            actor="someone",
            now=NOW + timedelta(hours=1),
            issues={"opencti:v1": critical, "opencti:v2": low},
        )
        await session.commit()
        await session.refresh(source)

        assert new.severity == "P1" and new.sla_due_at is not None
        assert source.severity == "P3"
        assert clock.as_utc(source.sla_due_at) == NOW + timedelta(hours=1 + case_severity.DEFAULT_SLA_HOURS["P3"])


async def test_a_merge_takes_the_most_urgent_severity_and_never_relaxes() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        p1_sla, own_sla = NOW + timedelta(days=2), NOW + timedelta(days=5)
        blank = _case(org_id, "No priority", None, None)
        p1 = _case(org_id, "P1", "P1", p1_sla)
        session.add_all([blank, p1])
        await session.commit()
        blank_id, p1_id = blank.id, p1.id

        survivor = await case_merge.merge_cases(
            session, organization_id=org_id, vertical="cyber", target_id=blank_id, source_ids=[p1_id], actor="a"
        )
        await session.commit()
        assert survivor.severity == "P1" and clock.as_utc(survivor.sla_due_at) == p1_sla
        notes = (
            await session.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == blank_id, CtemCaseEvent.kind == "note")
            )
        ).scalars()
        assert any(case_merge.MERGE_PRIORITY_REASON in (e.reason or "") for e in notes)

        keeper = _case(org_id, "Keeper P1", "P1", own_sla)
        p3 = _case(org_id, "P3", "P3", NOW + timedelta(days=1))
        session.add_all([keeper, p3])
        await session.commit()
        kept = await case_merge.merge_cases(
            session, organization_id=org_id, vertical="cyber", target_id=keeper.id, source_ids=[p3.id], actor="a"
        )
        await session.commit()
        assert kept.severity == "P1" and clock.as_utc(kept.sla_due_at) == own_sla
