"""A grouped CTEM decision drops the cases a delete, a purge or a close cancels (#2816), on PostgreSQL."""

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
from app.models.agent import Agent
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_delete, decision_group_cards
from app.services.ctem.decisions import decision_groups as groups
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
OPTIONS = ["install_agent", "connect_scanner", "ticket_instead"]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemgroupprune", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The released signals are confirmed without a scope gate run."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def decide_again(db: Any, rows: list[CtemSignal], **_: Any) -> dict[str, int]:
        return {"confirmed": len(rows)}

    monkeypatch.setattr(gate_store, "_decide_again", decide_again)


def _ask() -> dict[str, Any]:
    return {
        "question": "How should this asset be measured?",
        "options": [{"key": k, "label": k.replace("_", " ").capitalize()} for k in OPTIONS],
        "recommendation": "install_agent",
    }


async def _world(session: Any, n: int = 3) -> dict[str, Any]:
    """*n* first-measure cases, each opened by a signal, their gates folded into one group card."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Admin",
        hashed_password="x",
        role="admin",
    )
    session.add_all([org, admin])
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Loop", user_id=admin.id)
    session.add(agent)
    await session.flush()
    cases = [
        CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title=f"Measure host-{i} for the first time (no test evidence yet)",
            trigger_path="control_decay",
            remediation_kind="measure",
            keys=[f"measure:host-{i}"],
            pinned_issues=[],
            state="new",
            state_since=NOW,
            severity="P3",
            sla_due_at=NOW + timedelta(days=30),
        )
        for i in range(n)
    ]
    session.add_all(cases)
    await session.flush()
    session.add_all(
        [
            CtemSignal(
                organization_id=org.id,
                trigger_path="control_decay",
                lens="inside",
                source_provider="opencti",
                subject_kind="asset",
                subject_ref=f"host-{i}",
                dedupe_key=f"d-{uuid.uuid4().hex[:8]}",
                state="case_opened",
                case_id=case.id,
                recorded_via="listener",
                recorded_by="system",
            )
            for i, case in enumerate(cases)
        ]
    )
    items = [
        WorkItem(
            user_id=admin.id,
            owner_agent_id=agent.id,
            title=case.title,
            correlation_key=f"ctem:validation:{case.id}",
            status="open",
            needs_human=True,
            waits_for_user_id=admin.id,
            ask=_ask(),
            due_at=NOW + timedelta(days=i + 1),
        )
        for i, case in enumerate(cases)
    ]
    session.add_all(items)
    await session.commit()
    assert await groups.consolidate(session, now=NOW) == n
    await session.commit()
    group = (
        await session.execute(
            select(WorkItem).where(WorkItem.correlation_key.like(f"{decision_group_cards.GROUP_PREFIX}%"))
        )
    ).scalar_one()
    assert group.title.startswith(f"CTEM: {n} decision(s) grouped") and group.needs_human is True
    return {
        "admin": admin,
        "org": org.id,
        "cases": [c.id for c in cases],
        "items": [i.id for i in items],
        "group": group.id,
    }


async def _group(session: Any, group_id: uuid.UUID) -> Any:
    session.expire_all()
    return await session.get(WorkItem, group_id)


def _member_items(group: Any) -> list[str]:
    return [m["item_id"] for m in group.payload["group"]["members"]]


async def _delete(session: Any, world: dict[str, Any], case_ids: list[uuid.UUID]) -> None:
    cases, _ = await case_delete.select_cases(session, organization_id=world["org"], case_ids=case_ids)
    await case_delete.delete_cases(session, cases, actor=world["admin"], dry_run=False, now=NOW)
    await session.commit()


async def test_a_bulk_delete_of_one_case_drops_it_from_the_card() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        await _delete(session, world, [world["cases"][0]])
        group = await _group(session, world["group"])
        assert group.status == "blocked" and group.needs_human is True
        assert _member_items(group) == [str(i) for i in world["items"][1:]]
        assert group.title.startswith("CTEM: 2 decision(s) grouped")
        assert "2 first-measure" in group.ask["question"]
        assert group.due_at == NOW + timedelta(days=2)  # the deleted case held the earliest due date


async def test_a_bulk_delete_of_every_case_closes_the_card() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        await _delete(session, world, world["cases"])
        group = await _group(session, world["group"])
        assert group.status == "cancelled" and group.needs_human is False
        assert group.result == decision_group_cards.EMPTIED_GROUP_RESULT and group.completed_at is not None


async def test_a_purge_of_every_signal_case_closes_the_card() -> None:
    from app.services.ctem.scheduling import signal_purge as ctem_signal_purge

    async def progress(_: int) -> None:
        return None

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        assert await ctem_signal_purge.purge_cases(sessions, world["admin"].id, progress=progress) == 3
        group = await _group(session, world["group"])
        assert group.status == "cancelled" and group.needs_human is False
        members = (await session.execute(select(WorkItem).where(WorkItem.id.in_(world["items"])))).scalars().all()
        assert {m.status for m in members} == {"cancelled"}


async def test_a_card_left_stale_by_an_earlier_delete_heals_and_approve_all_answers_the_live_cases() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        # What a delete before #2816 left: the case's item cancelled, the card untouched.
        stale = await session.get(WorkItem, world["items"][0])
        stale.status = "cancelled"
        stale.needs_human = False
        await session.commit()
        assert await groups.prune_open_groups(session, now=NOW) == 1
        await session.commit()
        assert await groups.prune_open_groups(session, now=NOW) == 0  # idempotent
        group = await _group(session, world["group"])
        assert _member_items(group) == [str(i) for i in world["items"][1:]]
        answered, waiting = await groups.fan_out(
            session,
            group,
            option=decision_group_cards.APPROVE_ALL,
            answer={"option": decision_group_cards.APPROVE_ALL},
            note="ANSWERED",
        )
        assert set(answered) == set(world["items"][1:]) and waiting is False


async def test_a_live_group_with_live_members_is_left_as_it_was() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        before = await _group(session, world["group"])
        title, members = before.title, _member_items(before)
        assert await groups.prune_open_groups(session, now=NOW) == 0
        await session.commit()
        after = await _group(session, world["group"])
        assert after.title == title and _member_items(after) == members and after.status == "blocked"
