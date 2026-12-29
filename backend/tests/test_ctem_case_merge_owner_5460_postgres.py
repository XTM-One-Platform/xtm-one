"""#5460: a merge never lets the folded case's owner event explain the survivor's owner.

A merge moves every history event of the merged case to the survivor with its own time, so a
newer merged case's ``owner`` event used to become the survivor's newest one: ``owner_reason``,
``owner_basis`` and ``owner_route`` described the folded case while the owner columns were unchanged.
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
from app.models.user import User
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_merge
from app.services.ctem.cases import case_owner as ctem_case_owner
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
GROUP_A = f"{ctem_case_owner.FROM_GROUP}: All Windows x86_64 (10 of 11 devices of the case)"
GROUP_B = f"{ctem_case_owner.FROM_GROUP}: All MacOS x86_64 (1 of 1 devices of the case)"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemmergeowner", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _gate_opens_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope gate decides ``case`` on every source signal: these tests are about the merge."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def evaluate(db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


def _issue(ext: str, cve: str, product: str, vendor: str) -> SourceIssue:
    return SourceIssue(
        source="opencti", external_id=ext, name=cve, cve=cve, product=product, vendor=vendor, fixed_version="9.9.9"
    )


async def _two_cases(session: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An organization, an owner, and two cases (survivor first); answers (org, survivor, merged)."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"o-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x")
    session.add_all([org, user])
    await session.flush()
    issues = [_issue("v1", "CVE-1", "Tomcat", "Apache"), _issue("o1", "CVE-9", "OpenSSL", "OpenSSL")]
    await store.apply_recompute(session, organization_id=org.id, vertical="cyber", issues=issues, now=NOW)
    survivor, merged = sorted(
        (await session.execute(select(CtemCase))).scalars(), key=lambda c: "Tomcat" not in c.title
    )
    for case in (survivor, merged):
        case.owner_user_id = user.id
        case.owner_group_id = None
    owner = str(user.id)
    session.add_all(
        [
            CtemCaseEvent(case_id=survivor.id, actor="system", kind="owner", at=NOW, to_value=owner, reason=GROUP_A),
            # The merged case is newer: its owner event is newer than the survivor's.
            CtemCaseEvent(
                case_id=merged.id,
                actor="system",
                kind="owner",
                at=NOW + timedelta(days=2),
                to_value=owner,
                reason=GROUP_B,
            ),
        ]
    )
    await session.commit()
    return org.id, survivor.id, merged.id


async def _events(session: Any, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    return list(
        (
            await session.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at.desc())
            )
        ).scalars()
    )


async def test_a_merged_newer_case_never_gives_the_survivor_its_owner_basis(monkeypatch: pytest.MonkeyPatch) -> None:
    """The acceptance test of #5460: group A's basis stays, owner unchanged, both histories kept."""
    from app.services.ctem.cases import case_topics

    queued: list[Any] = []
    monkeypatch.setattr(case_topics, "queue_owner_changed", lambda *a, **k: queued.append((a, k)), raising=False)
    async with _database() as sessions, sessions() as session:
        org_id, survivor_id, merged_id = await _two_cases(session)
        owner_before = (await session.get(CtemCase, survivor_id)).owner_user_id
        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=survivor_id,
            source_ids=[merged_id],
            actor="agent-1",
            now=NOW + timedelta(days=3),
        )
        await session.commit()
        survivor = await session.get(CtemCase, survivor_id)
        assert (survivor.owner_user_id, survivor.owner_group_id) == (owner_before, None)
        events = await _events(session, survivor_id)
        details = ctem_case_owner.owner_details(events)
        assert details["owner_reason"] == GROUP_A
        assert details["owner_basis"]["name"] == "All Windows x86_64"
        assert details["owner_route"]["set_by"] is None
        reasons = [e.reason for e in events if e.kind == "owner"]
        assert GROUP_A in reasons and GROUP_B in reasons  # the history keeps both cases' events
        restated = next(e for e in events if e.kind == "owner")
        assert restated.from_value == restated.to_value == str(owner_before)
        assert queued == []  # no ctem_case.owner_changed for a merge (#5363)


async def test_a_person_set_owner_is_restated_as_it_was() -> None:
    """An owner a person set is never re-routed by a merge: their event is re-stated."""
    async with _database() as sessions, sessions() as session:
        org_id, survivor_id, merged_id = await _two_cases(session)
        survivor = await session.get(CtemCase, survivor_id)
        person = str(survivor.owner_user_id)
        session.add(
            CtemCaseEvent(
                case_id=survivor_id,
                actor=person,
                kind="owner",
                at=NOW + timedelta(hours=1),
                from_value=person,
                to_value=person,
                reason="took it",
            )
        )
        await session.commit()
        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=survivor_id,
            source_ids=[merged_id],
            actor=person,
            now=NOW + timedelta(days=3),
        )
        await session.commit()
        details = ctem_case_owner.owner_details(await _events(session, survivor_id))
        assert details["owner_reason"] == "took it"
        assert details["owner_route"]["set_by"] == person
