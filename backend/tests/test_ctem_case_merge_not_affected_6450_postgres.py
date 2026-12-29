# SPDX-License-Identifier: Apache-2.0

"""#6450: a merge takes no priority, SLA or scoping verdict from a case proven not affected.

A folded case scoped ``proven not affected`` raised the survivor to its P1 and 24 h SLA, and its later verdict
note became the survivor's. Every other folded case keeps raising it (#5690).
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
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.services.ctem.cases import (
    case_facts,
    case_fold,
    case_merge,
    duplicate_merge,
    exposure_read_record,
    not_relevant_hold,
    relevance_record,
    scoping_verdicts,
)
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases.case_scoping_origin import merged_from
from app.services.ctem.core import clock
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance
from app.services.ctem.scoping import settled_relevance as settled
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 22, 4, 28, 50, tzinfo=UTC)
OWN_SLA = NOW + timedelta(days=25)
FALSE_SLA = NOW + timedelta(hours=23)
AGENT = "11111111-1111-1111-1111-111111111111"
AFFECTED, NOT_AFFECTED, UNPROVEN = (
    scoping_verdicts.SCOPING_AFFECTED,
    scoping_verdicts.SCOPING_NOT_AFFECTED,
    scoping_verdicts.SCOPING_UNPROVEN,
)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemmergeurgency", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _case(session: Any, org_id: uuid.UUID, severity: str | None, sla: datetime | None, **over: Any) -> CtemCase:
    values: dict[str, Any] = {
        "organization_id": org_id,
        "vertical": "cyber",
        "title": f"Case {severity}",
        "remediation_kind": "manual",
        "keys": [],
        "pinned_issues": [],
        "state": "remediating",
        "state_since": NOW - timedelta(days=2),
        "severity": severity,
        "sla_due_at": sla,
        "created_at": NOW - timedelta(days=2),
    }
    case = CtemCase(**{**values, **over})
    session.add(case)
    await session.flush()
    return case


def _scope(session: Any, case: CtemCase, verdict: str, at: datetime, score: int, source: str = "") -> None:
    """The three events ``update_case`` writes for a verdict."""
    base = {"case_id": case.id, "actor": AGENT, "at": at}
    relevance = {"score": score, "bar": 50, "relevant": score >= 50}
    read = exposure_read_record.exposure_read_record(
        {"sources": [{"name": source or f"read {score}", "result": "seen"}]}
    )
    session.add_all(
        [
            CtemCaseEvent(**base, kind="note", reason=f"Verdict scoping: {verdict}."),
            CtemCaseEvent(
                **base,
                kind=case_relevance.RELEVANCE_KIND,
                evidence=json.dumps(relevance_record.relevance_record(relevance), sort_keys=True),
            ),
            CtemCaseEvent(**base, kind=scoping_verdicts.EXPOSURE_READ_KIND, evidence=json.dumps(read)),
        ]
    )


async def _events(session: Any, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at)
    return list((await session.execute(query)).scalars())


async def _merge(session: Any, target: CtemCase, *sources: CtemCase, now: datetime = NOW) -> None:
    await session.commit()
    await case_merge.merge_cases(
        session,
        organization_id=target.organization_id,
        vertical="cyber",
        target_id=target.id,
        source_ids=[s.id for s in sources],
        actor=AGENT,
        actor_kind="agent",
        now=now,
    )
    await session.commit()


async def _fold(session: Any, target: CtemCase, *sources: CtemCase) -> None:
    await session.commit()
    assert await case_fold.fold_keeping_urgency(
        session, target.organization_id, "cyber", target, list(sources), duplicate_merge.DUPLICATE_MERGE_REASON, NOW
    )
    await session.commit()


async def _sweep(session: Any, target: CtemCase, *sources: CtemCase) -> None:
    """The duplicate sweep: the cases share a fix key, the held one survives."""
    for case in (target, *sources):
        case.keys = ["patch:vulnerability/CVE-2026-0001"]
    await session.commit()
    assert await duplicate_merge.merge_open_duplicates(session, vertical="cyber", events=None, now=NOW) == len(sources)
    await session.commit()


@pytest.mark.parametrize("merge", [_merge, _fold, _sweep])
async def test_a_case_proven_not_affected_gives_nothing(merge: Any) -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        kept = await _case(session, org_id, "P3", OWN_SLA)
        folded = await _case(
            session, org_id, "P1", FALSE_SLA, due_at=FALSE_SLA, state="analyzing", created_at=NOW - timedelta(hours=1)
        )
        folded_id = folded.id
        _scope(session, kept, AFFECTED, NOW - timedelta(days=1), 55, "own")
        _scope(session, folded, NOT_AFFECTED, NOW - timedelta(seconds=15), 10, "folded")
        await merge(session, kept, folded)

        assert await session.get(CtemCase, folded_id) is None
        assert (kept.severity, clock.as_utc(kept.sla_due_at), kept.due_at) == ("P3", OWN_SLA, None)
        events = await _events(session, kept.id)
        scoping = view_of.scoping_of(events)
        assert scoping is not None
        assert (scoping["verdict"], scoping["score"], scoping["bar"]) == (AFFECTED, 55, 50)
        read = case_facts.exposure_read_of(events)
        assert read is not None and [s["name"] for s in read["sources"]] == ["own"]
        moved = [e for e in events if e.kind == "note" and NOT_AFFECTED in (e.reason or "")]
        assert [merged_from(e) for e in moved] == [str(folded_id)]
        assert not any(case_merge.MERGE_PRIORITY_REASON in (e.reason or "") for e in events)

        own_record = await settled.settled_record(session, kept)
        assert own_record is not None and own_record["score"] == 55
        with pytest.raises(rules.CaseRuleError, match="proven affected"):
            await store.update_case(
                session,
                kept,
                actor=AGENT,
                actor_kind="agent",
                state="resolved",
                resolution_kind="not_relevant",
                evidence="Not relevant.",
                now=NOW,
            )


@pytest.mark.parametrize("merge", [_merge, _fold])
@pytest.mark.parametrize("verdict", [AFFECTED, UNPROVEN, None])
async def test_every_other_folded_case_still_raises_the_survivor(merge: Any, verdict: str | None) -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        kept = await _case(session, org_id, "P3", OWN_SLA)
        folded = await _case(session, org_id, "P1", FALSE_SLA)
        _scope(session, kept, AFFECTED, NOW - timedelta(days=1), 55)
        if verdict:
            _scope(session, folded, verdict, NOW - timedelta(seconds=15), 20)
        await merge(session, kept, folded)

        assert (kept.severity, clock.as_utc(kept.sla_due_at)) == ("P1", FALSE_SLA)
        events = await _events(session, kept.id)
        scoping = view_of.scoping_of(events)
        assert scoping is not None and (scoping["verdict"], scoping["score"]) == (AFFECTED, 55)
        assert order.unconfirmed_exposure(events) is None


async def test_the_urgency_comes_from_the_other_folded_cases_only() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        kept = await _case(session, org_id, "P3", OWN_SLA)
        harmless = await _case(session, org_id, "P1", FALSE_SLA)
        real = await _case(session, org_id, "P2", NOW + timedelta(days=3))
        _scope(session, harmless, NOT_AFFECTED, NOW - timedelta(minutes=1), 10)
        await _merge(session, kept, harmless, real)
        assert (kept.severity, clock.as_utc(kept.sla_due_at)) == ("P2", NOW + timedelta(days=3))


async def test_an_unscoped_survivor_stays_unscoped_after_a_not_affected_fold() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        kept = await _case(session, org_id, "P3", OWN_SLA)
        folded = await _case(session, org_id, "P1", FALSE_SLA)
        _scope(session, folded, AFFECTED, NOW - timedelta(hours=1), 60)
        _scope(session, folded, NOT_AFFECTED, NOW - timedelta(minutes=1), 10)
        await _merge(session, kept, folded)
        events = await _events(session, kept.id)
        assert view_of.scoping_of(events) is None and case_facts.exposure_read_of(events) is None
        assert not_relevant_hold.scoping_of(events) is None
        assert await not_relevant_hold.held(session, kept, now=NOW) is None
        assert kept.severity == "P3"

        # Its own verdict, once written, is the one served.
        _scope(session, kept, UNPROVEN, NOW + timedelta(hours=1), 40)
        await session.flush()
        scoping = view_of.scoping_of(await _events(session, kept.id))
        assert scoping is not None and (scoping["verdict"], scoping["score"]) == (UNPROVEN, 40)


async def test_an_unscoped_survivor_takes_a_verdict_that_is_not_a_not_affected_one() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        kept = await _case(session, org_id, "P3", OWN_SLA)
        affected = await _case(session, org_id, "P1", FALSE_SLA)
        harmless = await _case(session, org_id, "P1", FALSE_SLA)
        _scope(session, affected, AFFECTED, NOW - timedelta(hours=1), 60, "affected")
        _scope(session, harmless, NOT_AFFECTED, NOW - timedelta(minutes=1), 10)
        await _merge(session, kept, affected, harmless)
        events = await _events(session, kept.id)
        scoping, read = view_of.scoping_of(events), case_facts.exposure_read_of(events)
        assert scoping is not None and (scoping["verdict"], scoping["score"]) == (AFFECTED, 60)
        assert read is not None and read["sources"][0]["name"] == "affected"


async def test_a_verdict_its_case_overruled_never_comes_back_through_a_second_merge() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        first = await _case(session, org_id, "P1", FALSE_SLA)
        middle = await _case(session, org_id, "P1", FALSE_SLA)
        last = await _case(session, org_id, "P3", OWN_SLA)
        first_id = first.id
        _scope(session, first, AFFECTED, NOW - timedelta(minutes=1), 60)
        _scope(session, middle, NOT_AFFECTED, NOW - timedelta(hours=1), 10)
        await _merge(session, middle, first)
        await _merge(session, last, middle, now=NOW + timedelta(minutes=1))
        events = await _events(session, last.id)
        assert view_of.scoping_of(events) is None
        assert (last.severity, clock.as_utc(last.sla_due_at)) == ("P3", OWN_SLA)
        assert str(first_id) in {merged_from(e) for e in events if e.kind == "note"}


# --- The repair of the cases raised before the fix ----------------------------------------------
