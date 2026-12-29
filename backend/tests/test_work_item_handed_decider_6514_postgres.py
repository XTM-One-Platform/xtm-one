"""The owner agent of a handed item names its own fleet's decider (#6514).

An agent of fleet A files an item in A's workspace for an agent of fleet B. The
decider of B reads B's workspace, not A's: naming them was refused, so B's agent
filed a second item for the same decision. The owner agent may now name a person
who reads its own home fleet's workspace. The stored recipient opens that one
item (#901) and nothing else of A's workspace; every other refusal stands.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.work_item as wi_service
from app.models.fleet import FleetMember
from app.models.work_item import WorkItem
from app.models.workspace import Workspace
from app.services.company_managed_writes import agent_writer, person_writer
from app.services.ctem.cases import decision_route
from app.services.ctem.decisions import decision_routing as routing
from tests.test_work_item_handed_to_owner_postgres import _fleet, _hand, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _pointed_at_db, _temp_database

pytestmark = pytest.mark.integration

_ASK = {
    "question": "Publish the report today?",
    "context": "The report is ready and the partner waits for it.",
    "options": [{"key": "A", "label": "Publish"}, {"key": "B", "label": "Wait"}],
    "recommendation": "A",
}
_CASE = uuid.UUID("00000000-0000-4000-8000-0000000006c1")
_REFUSED = "cannot see this work item"


class _Offices:
    """Fleet A (the filer's) and fleet B (the holder's), connected; the decider reads B's workspace only."""

    filer: Any
    holder: Any
    decider: Any
    outsider: Any
    filing_agent: Any
    owner_agent: Any
    a_workspace: uuid.UUID


async def _offices(sessions: async_sessionmaker[AsyncSession]) -> _Offices:
    made = _Offices()
    async with sessions() as session:
        made.filer = await _make_user(session, email="filer@example.com")
        made.holder = await _make_user(session, email="holder@example.com")
        made.decider = await _make_user(session, email="decider@example.com")
        made.outsider = await _make_user(session, email="outsider@example.com")
        made.filing_agent = await _private_agent(session, made.filer, name="Fleet A assistant")
        made.owner_agent = await _private_agent(session, made.holder, name="Fleet B assistant")
        fleet_a = await _fleet(session, made.filer, made.filing_agent, name="Alpha")
        fleet_b = await _fleet(session, made.holder, made.owner_agent, name="Beta")
        made.a_workspace = fleet_a.workspace_id
        await _share(session, fleet_b.workspace_id, made.decider)
        session.add(FleetMember(id=uuid.uuid4(), fleet_id=fleet_b.id, target_fleet_id=fleet_a.id, role="connected"))
        await session.commit()
    return made


async def _share(session: AsyncSession, workspace_id: uuid.UUID, person: Any) -> None:
    workspace = await session.get(Workspace, workspace_id)
    assert workspace is not None
    workspace.shared_user_ids = [str(person.id)]


async def _handed(o: _Offices, *, title: str = "handed") -> dict[str, Any]:
    item = await _hand(creator=o.filer, creating_agent=o.filing_agent, owner_agent=o.owner_agent, title=title)
    assert item["workspace_id"] == str(o.a_workspace), "the item is filed in the creator's fleet workspace"
    return item


async def _ask(item_id: str, *, agent: Any, person: Any, recipient: Any, **fields: Any) -> dict[str, Any] | None:
    """The needs_human write *agent* makes on the item in a run that acts for *person*."""
    return await wi_service.update_work_item(
        item_id,
        user_id=str(person.id) if person is not None else None,
        status="blocked",
        needs_human=True,
        ask=_ASK,
        recipient=str(recipient.email),
        writer=agent_writer(is_company_managed=bool(agent.is_company_managed), agent_id=agent.id),
        **fields,
    )


async def _stored(sessions: async_sessionmaker[AsyncSession], item_id: str) -> WorkItem:
    async with sessions() as session:
        row = await session.get(WorkItem, uuid.UUID(item_id))
        assert row is not None
        return row


async def _assert_untouched(sessions: async_sessionmaker[AsyncSession], item: dict[str, Any]) -> None:
    row = await _stored(sessions, item["id"])
    assert row.status == item["status"]
    assert not row.needs_human
    assert row.ask is None
    assert row.waits_for_user_id is None
    assert str(row.owner_agent_id) == item["owner_agent_id"]


@pytest.mark.asyncio
async def test_the_decider_of_the_receiving_fleet_sees_opens_and_answers_the_handed_item() -> None:
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with _pointed_at_db(sessions):
            item = await _handed(o)
            other = await _handed(o, title="another item of fleet A")
            before = await wi_service.get_work_item(item["id"], user_id=str(o.decider.id))
            asked = await _ask(item["id"], agent=o.owner_agent, person=o.holder, recipient=o.decider)
            bell = await wi_service.list_work_items_waiting_for_person(user_id=str(o.decider.id), limit=10)
            opened = await wi_service.get_work_item(item["id"], user_id=str(o.decider.id))
            listed = await wi_service.list_work_items(user_id=str(o.decider.id))
            other_view = await wi_service.get_work_item(other["id"], user_id=str(o.decider.id))
            readable, writable = await _tiers(sessions, o.decider)
            answered = await wi_service.answer_work_item(
                item["id"],
                user_id=str(o.decider.id),
                option="A",
                answered_by="decider",
                writer=person_writer(is_admin=False),
            )

    assert before is None, "nothing is readable before the decision names the person"
    assert asked is not None and asked["waits_for_user_id"] == str(o.decider.id)
    assert [row["id"] for row in bell] == [item["id"]]
    assert opened is not None and opened["ask"]["question"] == _ASK["question"]
    # This item only: no other item of fleet A's workspace, no access to the workspace.
    assert [row["id"] for row in listed] == [item["id"]]
    assert other_view is None
    assert o.a_workspace not in readable and o.a_workspace not in writable
    assert answered is not None and answered["payload"]["answer"]["option"] == "A"


async def _tiers(sessions: async_sessionmaker[AsyncSession], person: Any) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    async with sessions() as session:
        return await wi_service._workspace_tiers(session, str(person.id))


@pytest.mark.asyncio
async def test_a_person_who_reads_neither_workspace_is_refused_and_nothing_is_written() -> None:
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with _pointed_at_db(sessions):
            item = await _handed(o)
            with pytest.raises(ValueError, match=_REFUSED):
                await _ask(item["id"], agent=o.owner_agent, person=o.holder, recipient=o.outsider)
            await _assert_untouched(sessions, item)
            view = await wi_service.get_work_item(item["id"], user_id=str(o.outsider.id))
    assert view is None


@pytest.mark.asyncio
async def test_an_agent_that_is_not_the_stored_owner_gains_nothing() -> None:
    """An agent that may write the item, whose own fleet the decider reads: refused, also when it takes the item."""
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with sessions() as session:
            third = await _private_agent(session, o.filer, name="Third fleet assistant")
            fleet = await _fleet(session, o.filer, third, name="Gamma")
            await _share(session, fleet.workspace_id, o.decider)
            await session.commit()
        async with _pointed_at_db(sessions):
            item = await _handed(o)
            for agent in (o.filing_agent, third):
                with pytest.raises(ValueError, match=_REFUSED):
                    await _ask(item["id"], agent=agent, person=o.filer, recipient=o.decider)
            with pytest.raises(ValueError, match=_REFUSED):
                await _ask(item["id"], agent=third, person=o.filer, recipient=o.decider, owner_agent_id=str(third.id))
            await _assert_untouched(sessions, item)


@pytest.mark.asyncio
async def test_a_person_writing_the_item_gains_nothing() -> None:
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with _pointed_at_db(sessions):
            item = await _handed(o)
            with pytest.raises(ValueError, match=_REFUSED):
                await wi_service.update_work_item(
                    item["id"],
                    user_id=str(o.filer.id),
                    status="blocked",
                    needs_human=True,
                    ask=_ASK,
                    recipient=str(o.decider.id),
                    writer=person_writer(is_admin=False),
                )
            await _assert_untouched(sessions, item)


@pytest.mark.asyncio
async def test_an_unfiled_item_of_a_person_stays_closed_to_the_agents_fleet() -> None:
    """A personal item is in no workspace: its owner agent cannot open it to the people of its fleet."""
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with sessions() as session:
            row = WorkItem(
                id=uuid.uuid4(), user_id=o.holder.id, title="private", owner_agent_id=o.owner_agent.id, status="open"
            )
            session.add(row)
            await session.commit()
        async with _pointed_at_db(sessions):
            with pytest.raises(ValueError, match=_REFUSED):
                await _ask(str(row.id), agent=o.owner_agent, person=o.holder, recipient=o.decider)


@pytest.mark.asyncio
async def test_an_owner_agent_whose_fleet_is_archived_or_gone_names_nobody_new() -> None:
    from app.models.fleet import Fleet

    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with _pointed_at_db(sessions):
            item = await _handed(o)
            async with sessions() as session:
                member = (await session.scalars(_home_row(o.owner_agent.id))).one()
                fleet = await session.get(Fleet, member.fleet_id)
                assert fleet is not None
                # The person keeps opening the agent: the item stays its own, only the fleet is gone.
                o.owner_agent = await session.get(type(o.owner_agent), o.owner_agent.id)
                o.owner_agent.shared_user_ids = [str(o.filer.id)]
                fleet.is_archived = True
                await session.commit()
            with pytest.raises(ValueError, match=_REFUSED):
                await _ask(item["id"], agent=o.owner_agent, person=o.holder, recipient=o.decider)


def _home_row(agent_id: uuid.UUID) -> Any:
    from sqlalchemy import select

    return select(FleetMember).where(FleetMember.agent_id == agent_id, FleetMember.role == "member")


@pytest.mark.asyncio
async def test_a_company_managed_owner_agent_still_names_a_decider_only() -> None:
    """#2422 is read after the workspace check, unchanged: a fleet reader who decides nothing is not stored."""
    async with _temp_database() as sessions:
        o = await _offices(sessions)
        async with sessions() as session:
            seed = await _make_user(session, email="seed@example.com")
            admin = await _make_user(session, email="admin@example.com", is_admin=True)
            company = await _private_agent(session, seed, name="Company assistant")
            company.is_company_managed = True
            fleet = await _fleet(session, seed, company, name="Company")
            fleet.is_builtin = True
            workspace = await session.get(Workspace, fleet.workspace_id)
            assert workspace is not None
            workspace.shared_user_ids = [str(o.decider.id), str(admin.id)]
            await session.commit()
        async with _pointed_at_db(sessions):
            first = await _hand(creator=o.filer, creating_agent=o.filing_agent, owner_agent=company, title="one")
            second = await _hand(creator=o.filer, creating_agent=o.filing_agent, owner_agent=company, title="two")
            reader = await _ask(first["id"], agent=company, person=None, recipient=o.decider)
            decider = await _ask(second["id"], agent=company, person=None, recipient=admin)
            unreadable = await wi_service.get_work_item(first["id"], user_id=str(o.decider.id))
            with pytest.raises(ValueError, match=_REFUSED):
                await _ask(first["id"], agent=company, person=None, recipient=o.outsider)

    assert reader is not None and reader["waits_for_user_id"] != str(o.decider.id)
    assert unreadable is None
    assert decider is not None and decider["waits_for_user_id"] == str(admin.id)


@pytest.mark.asyncio
async def test_a_case_gate_still_follows_the_case_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6033: the person the owner agent names is context on the card, never the recipient."""
    async with _temp_database() as sessions:
        o = await _offices(sessions)

        async def _route(_db: object, _key: object) -> decision_route.DecisionRoute:
            return decision_route.DecisionRoute(user_id=o.holder.id, via=decision_route.VIA_OWNER)

        monkeypatch.setattr(routing, "gate_route", _route)
        async with sessions() as session:
            row = WorkItem(
                id=uuid.uuid4(),
                user_id=o.filer.id,
                title="review",
                workspace_id=o.a_workspace,
                owner_agent_id=o.owner_agent.id,
                created_by_agent_id=o.filing_agent.id,
                correlation_key=f"ctem:review:{_CASE}",
                status="open",
            )
            session.add(row)
            await session.commit()
        async with _pointed_at_db(sessions):
            asked = await _ask(str(row.id), agent=o.owner_agent, person=o.holder, recipient=o.decider)
            view = await wi_service.get_work_item(str(row.id), user_id=str(o.decider.id))

    assert asked is not None and asked["waits_for_user_id"] == str(o.holder.id)
    assert view is None
