# SPDX-License-Identifier: Apache-2.0

"""#6869 on PostgreSQL: the due date through a merge, a split, an update, a fold, the sweep and the boot repair."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.organization import Organization
from app.services import ctem_case_due as case_due
from app.services import ctem_case_due_repair as due_repair
from app.services import ctem_cases_store as store
from app.services.ctem.cases import case_fold, case_merge, case_severity, case_topics
from app.services.ctem.core import clock
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
CHOSEN = NOW + timedelta(days=35)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemcasedue", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _case(org_id: uuid.UUID, title: str, severity: str, sla: datetime, **kw: Any) -> CtemCase:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": org_id,
        "vertical": "cyber",
        "title": title,
        "remediation_kind": "manual",
        "keys": [],
        "pinned_issues": [],
        "state": "analyzing",
        "state_since": NOW,
        "severity": severity,
        "sla_due_at": sla,
        "due_at": sla,
        "created_at": NOW - timedelta(days=20),
        "updated_at": NOW - timedelta(days=9),
    }
    return CtemCase(**{**values, **kw})


async def _events(session: Any, case_id: uuid.UUID, kind: str) -> list[CtemCaseEvent]:
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == kind)
    return list(await session.scalars(query))


def _breaches(events: pending_events.PendingEvents) -> list[tuple[str, str]]:
    """``(case id, event id)`` of each SLA breach queued on *events*."""
    return [(str(data["case_id"]), event_id) for name, data, event_id in events.items if name == case_topics.CASE_SLA_BREACHED]


async def _choose(session: Any, case: CtemCase, due: datetime) -> None:
    await store.update_case(session, case, actor="someone", actor_kind="user", due_at=due, now=NOW)
    await session.commit()


async def test_a_chosen_date_is_recorded_and_a_merge_brings_no_choice() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        survivor = _case(org_id, "Survivor", "P3", NOW + timedelta(days=30))
        merged = _case(org_id, "Merged", "P1", NOW + timedelta(hours=9))
        session.add_all([survivor, merged])
        await session.commit()
        await _choose(session, merged, CHOSEN)
        assert merged.due_set_by == "someone" and len(await _events(session, merged.id, "due")) == 1

        await case_merge.merge_cases(
            session, organization_id=org_id, vertical="cyber", target_id=survivor.id, source_ids=[merged.id], actor="a"
        )
        await session.commit()
        await session.refresh(survivor)
        # The merged case's event is on the survivor; its date is still the SLA it took.
        assert len(await _events(session, survivor.id, "due")) == 1
        assert survivor.due_set_by is None
        assert case_due.due_of(survivor) == clock.as_utc(survivor.sla_due_at) == NOW + timedelta(hours=9)


async def test_confirming_the_date_shown_chooses_it() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        sla = NOW + timedelta(days=30)
        case = _case(org_id, "Confirmed", "P3", sla)
        session.add(case)
        await session.commit()
        await _choose(session, case, sla)
        await _choose(session, case, sla)
        assert case.due_set_by == "someone" and len(await _events(session, case.id, "due")) == 1
        case_due.move_sla(case, NOW)
        assert case_due.due_of(case) == sla


async def test_a_full_split_past_its_sla_is_not_born_overdue() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        source = _case(org_id, "Past", "P3", NOW - timedelta(days=5))
        session.add(source)
        await session.flush()
        session.add(CtemCaseIssue(case_id=source.id, source="opencti", external_id="v1", open=True))
        await session.commit()
        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Split",
            member_ids=["opencti:v1"],
            visible={"opencti:v1"},
            actor="someone",
            now=NOW,
        )
        await session.commit()
        own = NOW + timedelta(hours=case_severity.DEFAULT_SLA_HOURS["P3"])
        assert clock.as_utc(new.sla_due_at) == clock.as_utc(new.due_at) == own
        assert not case_severity.breached(new, NOW)


async def test_a_fold_moves_the_due_date_and_writes_one_line() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        survivor = _case(org_id, "Survivor", "P1", NOW + timedelta(days=4))
        # Less urgent but due sooner: the merge leaves it, the fold takes the earliest SLA of every case.
        other = _case(org_id, "Other", "P3", NOW + timedelta(days=2))
        session.add_all([survivor, other])
        await session.commit()
        assert await case_fold.fold_keeping_urgency(session, org_id, "cyber", survivor, [other], "fold", NOW)
        await session.commit()
        assert clock.as_utc(survivor.due_at) == clock.as_utc(survivor.sla_due_at) == NOW + timedelta(days=2)
        assert len(await _events(session, survivor.id, case_due.SLA_KIND)) == 1


async def test_a_sweep_raises_a_bounded_number_of_breaches_the_most_urgent_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(case_sweep, "SLA_BREACHES_PER_SWEEP", 2)
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        cases = [_case(org_id, f"{s} {d}", s, NOW - timedelta(days=d)) for s, d in (("P3", 9), ("P1", 1), ("P2", 3))]
        session.add_all(cases)
        await session.commit()
        raised: list[list[tuple[str, str]]] = []
        for _ in range(3):
            events = pending_events.PendingEvents()
            await case_sweep.sweep(session, events=events, now=NOW)
            await session.commit()
            raised.append(_breaches(events))
        assert [sorted(case_id for case_id, _ in found) for found in raised] == [
            sorted([str(cases[1].id), str(cases[2].id)]),
            [str(cases[0].id)],
            [],
        ], "the least urgent case waits for the next sweep"
        # A later SLA that passes too is a breach of its own, with an id of its own.
        case_due.move_sla(cases[0], NOW + timedelta(minutes=30))
        await session.commit()
        events = pending_events.PendingEvents()
        await case_sweep.sweep(session, events=events, now=NOW + timedelta(hours=1))
        again = _breaches(events)
        assert [case_id for case_id, _ in again] == [str(cases[0].id)]
        assert again[0][1] != raised[1][0][1]


async def test_the_boot_repair_settles_every_case_once_and_keeps_updated_at() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org_id = await _org(session)
            new_sla, old = NOW + timedelta(days=24), NOW - timedelta(days=24)
            early = _case(org_id, "Early", "P3", new_sla, due_at=old, sla_breached_at=old)
            owed = _case(org_id, "Owed", "P1", NOW - timedelta(days=1), due_at=old, sla_breached_at=old)
            chosen = _case(org_id, "Chosen", "P3", new_sla, due_at=CHOSEN)
            closed = _case(org_id, "Closed", "P3", new_sla, due_at=old, state="resolved")
            session.add_all([early, owed, chosen, closed])
            await session.flush()
            session.add(
                CtemCaseEvent(case_id=chosen.id, actor="someone", kind="due", at=old, to_value=CHOSEN.isoformat())
            )
            await session.commit()
            ids = {c.title: c.id for c in (early, owed, chosen, closed)}
        async with sessions() as session:
            totals = await due_repair.repair(session, now=NOW)
        assert totals == {"cases": 4, "repaired": 4, "chosen": 1, "breaches_owed": 1, "verticals": ["cyber"]}
        async with sessions() as session:
            held = {t: await session.get(CtemCase, i) for t, i in ids.items()}
            assert held["Early"].due_at == new_sla and held["Early"].sla_breached_at is None
            assert held["Chosen"].due_at == CHOSEN and held["Chosen"].due_set_by == "someone"
            assert held["Closed"].due_at == new_sla
            assert {c.updated_at for c in held.values()} == {NOW - timedelta(days=9)}
            assert len(await _events(session, ids["Early"], case_due.SLA_KIND)) == 1
            assert await _events(session, ids["Closed"], case_due.SLA_KIND) == []
        async with sessions() as session:
            again = await due_repair.repair(session, now=NOW)
        assert again["repaired"] == 0
